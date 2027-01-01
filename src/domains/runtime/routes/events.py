from src.kernel.audit.decorators import audited
import asyncio
import json
import os
import re
import threading
from typing import Annotated
from fastapi import APIRouter, HTTPException, Depends, Query, Request
from pydantic import BaseModel
from src.kernel.log_dedupe import WindowDeduper
from src.api.deps import (get_current_user_or_api_key, require_no_session_token,
                          require_org_member, require_runtime_read)
from src.kernel.config import log
from src.kernel.runtime_swallow_metrics import record_swallowed as _record_swallowed
from src.kernel.issue_ident import (
    native_issue_number, canonical_issue_ref, issue_id_candidates, is_pr_subscription_ref,
)
from src.kernel.event_scope import LEDGER_EVENT_TYPES as _LEDGER_EVENT_TYPES
from src.domains.runtime.vcs.event_types import resolve_event_title
from src.kernel.subgroup_routing import add_subgroup_routes


def _task_pr_number(task) -> str:
    from src.kernel.pr_scope import pr_number_from_env_extra
    return pr_number_from_env_extra((task or {}).get("env_extra"))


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
        if db_registry.current_domain() == "runtime":
            from src.kernel.session_manager import db as _main
            return _main.rollback()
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
from src.domains.runtime.db_read import runtime_read
from src.kernel.time_utils import normalize_event_time
from src.kernel.token_service import is_auth_401_error

router = APIRouter(prefix="/api/events", tags=["events"])


def _enforce_repo_session_read_scope(user: dict, repo_keys):
    from src.domains.runtime.routes.issues import _enforce_session_repo_scope
    _enforce_session_repo_scope(user, repo_keys)


def _redispatch_scene_override(evt: dict) -> str:
    _scene = (evt.get("scene_id") or "").strip()
    if not _scene:
        return ""
    from src.domains.runtime.pipeline.event_pipeline import _is_pr_subscription_task
    if _is_pr_subscription_task(
            issue_id=evt.get("issue_id") or "",
            event_type=evt.get("event_type") or "",
            title=evt.get("title") or ""):
        return _scene
    log.info(f"[redispatch] seq={evt.get('seq')} drop event scene override: "
             f"event_scene={_scene}, issue={evt.get('issue_id') or ''}")
    return ""


def _engine_scope_extra(repo_bare: str, account_id) -> tuple[str, list]:
    from src.kernel.repo_key import repo_key_candidates

    _cands = repo_key_candidates(repo_bare or "")
    _ph = " OR ".join(["rc.owner_id = ?"] * len(_cands))
    extra = (
        " AND (ar.credential_id = 0"
        " OR rc.scope = 'global'"
        f" OR (rc.scope = 'repo' AND ({_ph}))"
    )
    params: list = [*_cands]
    username = ""
    if account_id:
        from src.domains.mgmt import public as _mgmt_public_scope
        username = _mgmt_public_scope.account_username_by_id_any(account_id)
    if username:
        extra += " OR (rc.scope = 'user' AND rc.owner_name = ?)"
        params.append(username)
    return extra + ")", params


def _local_engine_switch_on() -> bool:
    try:
        from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
        return bool(disable_recognize_local_engine())
    except Exception:
        return False


def _runtime_is_local_direct(runtime_id) -> bool:
    try:
        if not runtime_id:
            return False
        from src.domains.runtime.engine.service import runtime_credential_id
        from src.domains.runtime.engine.engine_select import is_local_direct_credential
        return bool(is_local_direct_credential(runtime_credential_id(runtime_id)))
    except Exception:
        return False


def _audit_admin_action(repo_key: str, target_seq: int, action: str, user: dict,
                         task_id: str = "", error: str = "",
                         extra: dict | None = None):
    try:
        from datetime import datetime, timezone
        from src.domains.runtime.event_store import append_event
        _actor = (user or {}).get("username", "") or "unknown"
        _ts = datetime.now(timezone.utc).isoformat()
        _target_repo = repo_key
        _target_issue = ""
        _related = False
        try:
            with runtime_read(_rt_db) as c:
                c.execute("SELECT repo_key, issue_id FROM events WHERE repo_key=? AND seq=?",
                          (repo_key, target_seq))
                _row = c.fetchone()
            if _row:
                if _row[0]:
                    _target_repo = _row[0]
                _target_issue = _row[1] or ""
                _related = bool(_target_issue and _target_issue not in ("", "#0"))
                if not _related:
                    _target_issue = ""
        except Exception as e:
            log.warning(f"_audit_admin_action target lookup failed ({action} event #{target_seq}): {e}")
            _target_repo = repo_key
            _target_issue = ""
            _related = False
        append_event(
            repo_key=_target_repo,
            event_type="admin_action",
            title=f"Admin {action}: event #{target_seq}",
            issue_id=_target_issue,
            agent_type="",
            source="admin",
            actor=_actor,
            summary=f"管理员 {_actor} 对事件 #{target_seq} 执行 {action}"
                    + (f"（关联任务 {task_id}）" if task_id else ""),
            payload={
                "action": action,
                "actor": _actor,
                "time": _ts,
                "target_event_seq": target_seq,
                "target_task_id": task_id,
                "related": _related,
                **({"error": error} if error else {}),
                **({k: v for k, v in (extra or {}).items() if v not in (None, "")}),
            },
            status="completed",
        )
    except Exception as e:
        log.warning(f"_audit_admin_action failed ({action} event #{target_seq}): {e}")


_SELF_LOOP_REASONS = ("self_loop", "self_loop_path_b", "outbound_ledger_hit")
_CONTENT_SKIP_REASONS = ("outbound_ledger_hit",)
_SELF_LOOP_REASONS_SQL = "(" + ",".join("?" for _ in _SELF_LOOP_REASONS) + ")"
_SELF_SERVICE_ACTION = "clear_self_loop_redispatch"
_ISSUE_LEDGER_CONTENT_TYPES = {
    "issue_opened": "issue",
    "issue_updated": "issue_edit",
    "issue_closed": "issue_close",
    "issue_reopened": "issue_meta",
    "issue_assigned": "issue_meta",
    "issue_labeled": "issue_meta",
}


def _self_loop_payload(evt: dict) -> dict:
    pl = evt.get("payload") or {}
    if isinstance(pl, str):
        import json as _pj
        try:
            pl = _pj.loads(pl)
        except Exception:
            pl = {}
    return pl if isinstance(pl, dict) else {}


def _is_internal_trigger_event(evt: dict) -> bool:
    return bool(_self_loop_payload(evt).get("_grape_internal_trigger"))


def _self_loop_issue_number(payload: dict) -> str:
    _oa = payload.get("object_attributes")
    _oa = _oa if isinstance(_oa, dict) else {}
    _issue = payload.get("issue")
    _issue = _issue if isinstance(_issue, dict) else {}
    return str(_oa.get("iid") or _oa.get("number") or _issue.get("number") or "")


def _self_loop_event_meta(evt: dict) -> tuple[str, str, str]:
    try:
        evt_type = evt.get("event_type", "") or ""
        if evt_type not in _LEDGER_EVENT_TYPES:
            return ("", "", "")
        pl = _self_loop_payload(evt)
        if not pl or pl.get("_grape_internal_trigger"):
            return ("", "", "")
        from src.kernel.repo_key import parse_repo_key
        prov = parse_repo_key(evt.get("repo_key", "") or "")[0]
        ct = _ISSUE_LEDGER_CONTENT_TYPES.get(evt_type)
        if ct:
            return (prov, ct, _self_loop_issue_number(pl))
        from src.kernel.outbound_ledger import extract_event_content_id
        cid = extract_event_content_id(prov, pl)
        return (prov, "issue_comment", str(cid or ""))
    except Exception as e:
        log.warning(f"[self-loop-clear] event meta extract failed: {e}")
        return ("", "", "")


def _self_loop_replay_bypass(evt: dict) -> dict:
    prov, ct, cid = _self_loop_event_meta(evt)
    return {
        "repo_key": evt.get("repo_key", "") or "",
        "event_type": evt.get("event_type", "") or "",
        "issue_id": evt.get("issue_id", "") or "",
        "provider": prov,
        "content_type": ct,
        "content_id": cid,
        "reasons": list(_SELF_LOOP_REASONS),
    }


def _self_loop_path_b_verdict(evt: dict, actor: str) -> bool | None:
    evt_type = evt.get("event_type", "") or ""
    repo_key = evt.get("repo_key", "") or ""
    try:
        from src.kernel.token_resolver import TokenResolver, create_action_handler
        from src.domains.mgmt.public import create_provider_from_repo_key
        provider = create_provider_from_repo_key(repo_key)
        config_result = TokenResolver(provider).resolve_config_level(repo_key)
        config_result.issue_id = evt.get("issue_id", "") or ""
        handler = create_action_handler(config_result)
        if handler is None:
            return False
        return bool(handler.is_self_loop_actor(actor, evt_type, config_result))
    except Exception as e:
        log.warning(f"[self-loop] path B verdict failed: {e}")
        return None


def _self_loop_actor_verdict(evt: dict, actor: str) -> str | None:
    evt_type = evt.get("event_type", "") or ""
    repo_key = evt.get("repo_key", "") or ""
    if not actor or not repo_key:
        return None
    try:
        from src.kernel.self_loop_guard import SELF_LOOP_EVENT_TYPES
        from src.domains.mgmt.public import get_all_bot_usernames
        bot_usernames = get_all_bot_usernames()
    except Exception as e:
        log.warning(f"[self-loop] bot usernames resolve failed: {e}")
        return None
    if not isinstance(bot_usernames, (list, tuple, set, frozenset)):
        return None
    if evt_type in SELF_LOOP_EVENT_TYPES and actor in bot_usernames:
        return "self_loop"
    path_b = _self_loop_path_b_verdict(evt, actor)
    if path_b is None:
        return None
    if path_b:
        return "self_loop_path_b"
    return ""


def _self_loop_block_info(evt: dict) -> dict:
    info = {"blocked": False, "reason": "", "source": "", "actor": "",
            "provider": "", "content_type": "", "content_id": ""}
    evt_type = evt.get("event_type", "") or ""
    if evt_type not in _LEDGER_EVENT_TYPES:
        return info
    if _is_internal_trigger_event(evt):
        log.info(f"[self-loop-clear] internal-trigger event, skip guard: "
                 f"repo={evt.get('repo_key', '')} issue={evt.get('issue_id', '')} type={evt_type}")
        return info
    prov, ct, cid = _self_loop_event_meta(evt)
    info.update(provider=prov, content_type=ct, content_id=cid)
    actor = ""
    try:
        from src.domains.runtime.pipeline.event_pipeline import resolve_actor
        actor = resolve_actor(_self_loop_payload(evt), evt) or ""
    except Exception as e:
        log.warning(f"[self-loop] actor resolve failed: {e}")
    info["actor"] = actor
    verdict = _self_loop_actor_verdict(evt, actor)
    if verdict:
        info.update(blocked=True, reason=verdict, source="actor")
        return info
    skip_reasons = _CONTENT_SKIP_REASONS + (_SELF_LOOP_REASONS if verdict is None else ())
    try:
        with runtime_read(_rt_db) as c:
            _ph = "(" + ",".join("?" for _ in skip_reasons) + ")"
            c.execute("SELECT reason FROM event_skipped WHERE repo_key=? AND issue_id=? "
                      f"AND event_type=? AND reason IN {_ph} LIMIT 1",
                      (evt.get("repo_key", "") or "", evt.get("issue_id", "") or "", evt_type,
                       *skip_reasons))
            row = c.fetchone()
        if row:
            info.update(blocked=True, reason=row[0] or "", source="event_skipped")
            return info
    except Exception as e:
        log.warning(f"[self-loop-clear] fallback skip check failed (allow-through): {e}")
    if prov and cid:
        try:
            from src.kernel.outbound_ledger import is_our_outbound, content_hash_md5
            _hash = ""
            if ct == "issue_edit":
                _oa = _self_loop_payload(evt).get("object_attributes")
                _desc = str((_oa if isinstance(_oa, dict) else {}).get("description") or "")
                _hash = content_hash_md5(_desc) if _desc else ""
            if is_our_outbound(prov, evt.get("repo_key", "") or "", ct, cid,
                               content_hash=_hash):
                info.update(blocked=True, reason="outbound_ledger_hit", source="ledger")
        except Exception as e:
            log.warning(f"[self-loop-clear] ledger check failed (allow-through): {e}")
    return info


def _user_can_manage_event_repo(user: dict, repo_key: str) -> bool:
    if not repo_key:
        return False
    uid = str((user or {}).get("id") or "").strip()
    if not uid:
        return False
    try:
        from src.domains.mgmt.public import user_can_manage_repo
        return bool(user_can_manage_repo(uid, repo_key))
    except Exception as e:
        log.warning(f"[self-loop-clear] manage check failed user={uid} repo={repo_key}: {e}")
        return False


def _self_service_detail(seq: int, evt: dict, user: dict, info: dict) -> dict:
    return {
        "action": _SELF_SERVICE_ACTION,
        "event_seq": seq,
        "allowed": _user_can_manage_event_repo(user, evt.get("repo_key", "") or ""),
        "blocked": bool(info.get("blocked")),
        "reason_code": info.get("reason", "") or "",
        "requires_reason": True,
    }


def _clear_self_loop_markers(evt: dict, info: dict) -> dict:
    repo_key = evt.get("repo_key", "") or ""
    issue_id = evt.get("issue_id", "") or ""
    evt_type = evt.get("event_type", "") or ""
    cleared_skipped = 0
    from src.kernel.session_manager import db_lock
    with db_lock:
        c = _rt_db.cursor()
        c.execute(f"DELETE FROM event_skipped WHERE repo_key=? AND issue_id=? AND event_type=? "
                  f"AND reason IN {_SELF_LOOP_REASONS_SQL}",
                  (repo_key, issue_id, evt_type, *_SELF_LOOP_REASONS))
        cleared_skipped = int(c.rowcount or 0)
        _rt_db.commit()
    cleared_ledger = 0
    prov = info.get("provider", "") or ""
    ct = info.get("content_type", "") or ""
    cid = info.get("content_id", "") or ""
    if prov and ct and cid:
        try:
            from src.kernel.outbound_ledger import forget_outbound
            cleared_ledger = int(forget_outbound(prov, repo_key, ct, cid) or 0)
        except Exception as e:
            log.warning(f"[self-loop-clear] ledger clear failed seq={evt.get('seq')}: {e}")
    return {"cleared_skipped": cleared_skipped, "cleared_ledger": cleared_ledger,
            "clear_scope": "issue_type_level"}


def _audit_self_loop_clear(repo_key: str, seq: int, user: dict, reason: str,
                           counts: dict) -> None:
    _extra = {"reason": reason, "repo_key": repo_key, **counts}
    _audit_admin_action(repo_key, seq, _SELF_SERVICE_ACTION, user, extra=_extra)
    try:
        from src.domains.mgmt.public import log_audit
        log_audit("event_self_loop_cleared", operator_id=(user or {}).get("id") or 0,
                  detail={
                      "actor": (user or {}).get("username", "") or "unknown",
                      "repo_key": repo_key,
                      "event_seq": seq,
                      "reason": reason,
                      **counts,
                  })
    except Exception as e:
        log.warning(f"[self-loop-clear] log_audit failed seq={seq}: {e}")


def _finalize_self_loop_clear(seq: int, user: dict, reason: str) -> dict:
    _reason = (reason or "").strip()
    if not _reason:
        return {}
    try:
        evt = _load_event(seq)
        if not evt:
            return {}
        info = _self_loop_block_info(evt)
        if not info.get("blocked"):
            return {}
        if not _user_can_manage_event_repo(user, evt.get("repo_key", "") or ""):
            log.warning(f"[self-loop-clear] seq={seq} post-dispatch permission lost, skip clear")
            return {}
        counts = _clear_self_loop_markers(evt, info)
        _audit_self_loop_clear(evt.get("repo_key", "") or "", seq, user, _reason, counts)
        log.info(f"[redispatch] seq={seq} self-loop marker cleared after redispatch "
                 f"by {user.get('username', '') or user.get('id', '')}: {counts}")
        return counts
    except Exception as e:
        log.warning(f"[self-loop-clear] seq={seq} post-dispatch clear failed: {e}")
        return {}


class EventEngineAttribution:

    def __init__(self, cursor, events: list[dict]):
        self._c = cursor
        self._events = {int(e["seq"]): e for e in events}
        self._task_runtime: dict[int, int] = {}
        self._task_status: dict[int, str] = {}
        self._session_runtime: dict[tuple, int] = {}
        self._runtime_rows: dict[int, tuple | None] = {}
        self._scene_engine: dict[tuple, int] = {}
        self._instance_ids: dict[str, int | None] = {}
        self._name_rows: dict[str, tuple | None] = {}
        self._results: dict[int, dict] = {}
        self._preload()

    def _fetchall(self, sql: str, params) -> list:
        self._c.execute(sql, params)
        return list(self._c.fetchall() or [])

    def _fetchone(self, sql: str, params):
        self._c.execute(sql, params)
        return self._c.fetchone()

    def _preload(self):
        seqs = sorted(self._events)
        if not seqs:
            return
        ph = ",".join("?" * len(seqs))
        for seq, _rk, _at, rid in self._fetchall(
                "SELECT event_seq, repo_key, agent_type, runtime_id FROM agent_tasks "
                f"WHERE event_seq IN ({ph}) AND runtime_id IS NOT NULL AND runtime_id>0 "
                "ORDER BY created_at DESC, id DESC", seqs):
            seq = int(seq or 0)
            ev = self._events.get(seq)
            if not ev or seq in self._task_runtime:
                continue
            if (ev.get("repo_key") or "") and _rk != ev.get("repo_key"):
                continue
            if (ev.get("agent_type") or "") and _at != ev.get("agent_type"):
                continue
            self._task_runtime[seq] = int(rid or 0)
        for tseq, tstatus in self._fetchall(
                "SELECT event_seq, status FROM agent_tasks "
                f"WHERE event_seq IN ({ph}) ORDER BY created_at ASC, id ASC", seqs):
            self._task_status[int(tseq or 0)] = tstatus or ""
        pairs = sorted({(e.get("repo_key") or "", e.get("agent_type") or "")
                        for e in self._events.values()})
        conds = " OR ".join("(repo_key=? AND agent_type=? AND runtime_id>0)" for _ in pairs)
        args = [v for pair in pairs for v in pair]
        for rk, at, rid in self._fetchall(
                "SELECT repo_key, agent_type, runtime_id FROM devops_agent_session "
                f"WHERE {conds} ORDER BY id ASC", args):
            self._session_runtime.setdefault((rk or "", at or ""), int(rid or 0))
        self._ensure_runtime_rows(set(self._task_runtime.values())
                                  | set(self._session_runtime.values()))

    def _ensure_runtime_rows(self, rids):
        todo = sorted({int(r) for r in rids if r} - set(self._runtime_rows))
        if not todo:
            return
        ph = ",".join("?" * len(todo))
        rows = self._fetchall(
            "SELECT ar.id, ar.name, ar.credential_id, COALESCE(rc.device_name,''), "
            "COALESCE(rc.name,''), COALESCE(rc.last_ip,'') "
            "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id=ar.credential_id "
            f"WHERE ar.id IN ({ph})", todo)
        found = {int(r[0]): r for r in rows}
        for rid in todo:
            self._runtime_rows[rid] = found.get(rid)

    def _scene_engine_id(self, ev: dict) -> int:
        sid = (ev.get("scene_id") or "").strip()
        if not sid:
            return 0
        key = (sid, ev.get("agent_type") or "", ev.get("repo_key") or "")
        if key in self._scene_engine:
            return self._scene_engine[key]
        rid = 0
        try:
            from src.domains.mgmt.pipeline_config import get_scene_engine_binding
            binding = get_scene_engine_binding(
                sid, ev.get("agent_type") or "", repo_key=ev.get("repo_key") or "")
            ids = (binding or {}).get("engine_ids") or []
            if ids:
                rid = int(ids[0])
            else:
                # 节点绑定为 engine_runtime_uids 时 id 列表恒空，旧读法会
                # 落到 session 的陈旧引擎。uid 绑定才是权威，解析成现行 runtime 再归因。
                uids = (binding or {}).get("engine_uids") or []
                if uids:
                    import json as _json_uid
                    from src.domains.runtime.engine.engine_select import (
                        resolve_engine_uids_to_ids)
                    _ids_json = resolve_engine_uids_to_ids(
                        uids, ev.get("repo_key") or "", healthy_only=False)
                    _resolved = _json_uid.loads(_ids_json) if _ids_json else []
                    if _resolved:
                        rid = int(_resolved[0])
        except Exception:
            rid = 0
        self._scene_engine[key] = rid
        if rid:
            self._ensure_runtime_rows([rid])
        return rid

    def _instance_id(self, name: str) -> int | None:
        if name in self._instance_ids:
            return self._instance_ids[name]
        try:
            from src.domains.runtime.engine.instances import resolve_instance_id
            rid = resolve_instance_id(name)
        except Exception:
            rid = None
        self._instance_ids[name] = rid
        if rid:
            self._ensure_runtime_rows([rid])
        return rid

    def _runtime_by_name(self, name: str) -> tuple | None:
        if name in self._name_rows:
            return self._name_rows[name]
        row = self._fetchone(
            "SELECT ar.id, ar.name, ar.credential_id, COALESCE(rc.device_name,''), "
            "COALESCE(rc.name,''), COALESCE(rc.last_ip,'') "
            "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id=ar.credential_id "
            "WHERE ar.name=? ORDER BY (ar.credential_id=0) DESC, ar.status='online' DESC, ar.id ASC "
            "LIMIT 1", (name,))
        self._name_rows[name] = row
        if row:
            self._runtime_rows[int(row[0])] = row
        return row

    def _fill_engine(self, row, state: dict):
        if not row:
            return
        from src.domains.runtime.engine.instances import instance_name
        state["engine_name"] = row[1] or ""
        state["engine_instance"] = instance_name(row[1] or "engine", row[3] or "", row[2] or 0)
        state["engine_device"] = row[4] or ""
        state["engine_ip"] = row[5] or ""

    def resolve(self, seq: int) -> dict:
        seq = int(seq)
        if seq in self._results:
            return self._results[seq]
        ev = self._events.get(seq) or {}
        state = {"runtime_id": 0, "engine_name": "", "engine_instance": "",
                 "engine_device": "", "engine_ip": "", "engine_pending": False}
        runtime_id = self._task_runtime.get(seq, 0)
        _from_task = bool(runtime_id)
        if not runtime_id:
            runtime_id = self._scene_engine_id(ev)
            if not runtime_id:
                runtime_id = self._session_runtime.get(
                    (ev.get("repo_key") or "", ev.get("agent_type") or ""), 0)
        state["runtime_id"] = runtime_id
        if runtime_id:
            self._ensure_runtime_rows([runtime_id])
            self._fill_engine(self._runtime_rows.get(runtime_id), state)
        name = (ev.get("runtime") or "").strip()
        if not state["engine_instance"] and name:
            _ts = self._task_status.get(seq)
            _guard = bool(_ts) and _ts not in ("completed", "running")
            if not _guard:
                resolved = self._instance_id(name)
                if resolved:
                    state["runtime_id"] = resolved
                    self._fill_engine(self._runtime_rows.get(resolved), state)
                else:
                    row = self._runtime_by_name(name)
                    if row:
                        state["runtime_id"] = int(row[0])
                        self._fill_engine(row, state)
        if state["engine_instance"] and not _from_task:
            _ts2 = self._task_status.get(seq)
            if _ts2 and _ts2 not in ("completed", "running"):
                state["engine_pending"] = True
        from src.domains.runtime.event_store import canonical_engine_type
        state["engine_type"] = canonical_engine_type(state["engine_name"])
        state["runtime_id"] = state["runtime_id"] or None
        self._results[seq] = state
        return state


_AUTOPILOT_EXECUTION_PAYLOAD_KEYS = (
    "id", "task_id", "status", "retry_count", "error", "error_code",
    "started_at", "completed_at", "created_at", "agent_type", "agent_task_id",
)


def _load_autopilot_execution_detail(seq: int = 0, agent_task_id: str = "") -> dict | None:
    """autopilot 合成 seq 的域路由详情（Issue #7546）。

    autopilot 任务的 ``agent_tasks.event_seq`` 落在 ``AUTOPILOT_EVENT_SEQ_BASE``
    高位域，只记 ``autopilot_executions``、不写 events 表，events detail 直查
    live 表恒无行。本函数按 ``seq - BASE = execution.id`` 或任务关联
    ``agent_task_id`` 回读执行记录，合成与 live detail 同形的只读视图，供
    ``--seq`` / ``--task_id`` 两条审计路径定位；不写入、不改写历史 seq。
    """
    from src.kernel.issue_ident import AUTOPILOT_EVENT_SEQ_BASE, event_seq_domain

    seq_int = int(seq or 0)
    exec_id = (seq_int - AUTOPILOT_EVENT_SEQ_BASE
               if seq_int and event_seq_domain(seq_int) == "autopilot" else 0)
    _atid = str(agent_task_id or "").strip()
    if exec_id <= 0 and not _atid:
        return None

    execution: dict = {}
    linked_task: dict = {}
    from src.kernel.session_manager import db_lock
    with db_lock:
        c = _rt_db.cursor()
        try:
            c.execute("SELECT * FROM autopilot_executions LIMIT 0")
            cols = [str(d[0]) for d in (c.description or [])]
            if not cols:
                return None
            if exec_id > 0:
                c.execute("SELECT * FROM autopilot_executions WHERE id=? LIMIT 1",
                          (exec_id,))
            else:
                c.execute("SELECT * FROM autopilot_executions WHERE agent_task_id=? "
                          "ORDER BY id DESC LIMIT 1", (_atid,))
            row = c.fetchone()
            if not row:
                return None
            execution = dict(zip(cols, tuple(row)))
            _linked_id = str(execution.get("agent_task_id") or _atid or "").strip()
            if _linked_id:
                try:
                    _t = c.execute(
                        "SELECT issue_id, repo_key FROM agent_tasks WHERE id=?",
                        (_linked_id,)).fetchone()
                    if _t:
                        linked_task = {"issue_id": _t[0] or "", "repo_key": _t[1] or ""}
                except Exception as _te:  # noqa: BLE001 - 任务回链缺失不阻断执行记录回读
                    log.debug(f"autopilot detail linked task lookup failed id={_linked_id}: {_te}")
        except Exception as _e:  # noqa: BLE001 - 域路由失败按未找到降级，不改变 404 语义
            log.debug(f"autopilot detail execution lookup failed seq={seq_int} "
                      f"task={_atid}: {_e}")
            return None

    autopilot_task_id = int(execution.get("task_id") or 0)
    repo_key = linked_task.get("repo_key") or ""
    task_name = ""
    try:
        from src.domains.mgmt.public import autopilot_task_brief_any
        brief = autopilot_task_brief_any(autopilot_task_id) if autopilot_task_id else None
        if brief:
            repo_key = repo_key or (brief[0] or "")
            task_name = brief[1] or ""
    except Exception as _te:  # noqa: BLE001 - 任务简报缺失只影响标题，不阻断域路由
        log.debug(f"autopilot detail task brief failed id={autopilot_task_id}: {_te}")

    _status = str(execution.get("status") or "")
    _result_text = execution.get("result") or ""
    _error_text = execution.get("error") or ""
    _resolved_seq = (seq_int if seq_int
                     else AUTOPILOT_EVENT_SEQ_BASE + int(execution.get("id") or 0))
    return {
        "seq": _resolved_seq,
        "seq_scope": "autopilot",
        "seq_domain": "autopilot",
        "repo_key": repo_key,
        "issue_id": linked_task.get("issue_id") or "",
        "event_type": "autopilot_event",
        "source": "autopilot",
        "agent_type": execution.get("agent_type") or "",
        "title": task_name or "autopilot",
        "actor": "",
        "summary": _result_text or _error_text,
        "payload": {"autopilot_execution": {
            k: execution.get(k) for k in _AUTOPILOT_EXECUTION_PAYLOAD_KEYS if k in execution
        }},
        "status": _status,
        "created_at": normalize_event_time(execution.get("created_at") or ""),
        "runtime": "",
        "skill": "",
        "exit_code": None,
        "duration": None,
        "agent_logs": [],
        "agent_logs_truncated": False,
        "started_at": normalize_event_time(execution.get("started_at") or ""),
        "completed_at": normalize_event_time(execution.get("completed_at") or ""),
        "result": _result_text,
        "error": _error_text,
        "scene_id": "",
        "task_id": execution.get("agent_task_id") or _atid,
        "autopilot": {
            "execution_id": execution.get("id"),
            "task_id": autopilot_task_id,
            "name": task_name,
            "retry_count": execution.get("retry_count"),
            "error_code": execution.get("error_code") or "",
        },
        "failure_info": None,
        "completion_reason": "",
        "prev_seq": 0,
        "next_seq": 0,
        "prev_agent": "",
        "next_agent": "",
        "nav_scope": "autopilot",
        "nav_issue_id": "",
    }


@router.get("/detail/{seq}", operation_id="events_detail", summary="Event detail (result/log)", description="Event detail with payload/agent_logs/result for a seq.")
def get_event_detail(seq: int, user: dict = Depends(get_current_user_or_api_key),
                     task_id: str = ""):
    from src.kernel.session_manager import db_lock
    db = _rt_db
    with runtime_read(_rt_db) as c:
        _base_cols = ("seq, repo_key, issue_id, event_type, source, agent_type, title, actor, "
                      "summary, payload, status, created_at, runtime, skill, exit_code, duration, "
                      "NULL AS agent_logs, started_at, completed_at, result, structured_output, scene_id")
        # ：按列名探测决定是否选 failure_info（历史库/未迁移库无该列），
        # 仅缺列降级，其他 DB 错误不吞并（交由调用方按真实错误处理）。
        from src.domains.runtime.event_store import _events_column_exists
        _has_failure_info = _events_column_exists(c, "failure_info")
        _select_cols = _base_cols + (", failure_info" if _has_failure_info else "")
        c.execute(f"SELECT {_select_cols} FROM events WHERE seq=?", (seq,))
        row = c.fetchone()
        _col_names = [d[0] for d in (c.description or [])]

    from src.api.deps import check_repo_access, guard_repo_read
    from src.kernel.issue_ident import event_seq_domain

    # autopilot 合成 seq 不落 live events 表，按其高位域路由到
    # autopilot_executions 回读执行记录；命中即返回同形只读详情，不裸 404。
    if not row and event_seq_domain(seq) == "autopilot":
        _ap_detail = _load_autopilot_execution_detail(seq=seq)
        if _ap_detail:
            check_repo_access(user, _ap_detail.get("repo_key") or "")
            return _ap_detail

    # 任务行可能保留了非 live 域的 event_seq（历史脏数据），按该 seq
    # 定位恒 404。请求带 task_id 时按其实际 event_seq 反查 live 事件，闭合审计链；
    # 仍查不到则在 404 里回带 task_id_fallback 结构化提示，不静默丢失定位线索。
    # 回退数据与成功分支同口径：写入 detail 前先按任务所属仓库校验访问权，未授权
    # 随 403 收口，不把 repo_key/resolved_seq 暴露给无权用户。
    _task_id_fallback = None
    if not row and task_id:
        _task_id_fallback = {"requested_seq": seq, "task_id": task_id,
                             "status": "task_not_found"}
        try:
            with runtime_read(_rt_db) as c:
                _tr = c.execute("SELECT repo_key, event_seq FROM agent_tasks WHERE id=?",
                                (task_id,)).fetchone()
                if _tr:
                    _fb_repo = _tr[0] or ""
                    _fb_seq = int(_tr[1] or 0)
                    if _fb_repo:
                        _enforce_repo_session_read_scope(user, [_fb_repo])
                        guard_repo_read(user, "repo.pipeline.read", _fb_repo)
                    _task_id_fallback.update({"repo_key": _fb_repo, "resolved_seq": _fb_seq})
                    _fb_domain = event_seq_domain(_fb_seq)
                    if _fb_seq > 0:
                        c.execute(f"SELECT {_select_cols} FROM events WHERE seq=?", (_fb_seq,))
                        row = c.fetchone()
                        _col_names = [d[0] for d in (c.description or [])]
                        _task_id_fallback["status"] = (
                            "resolved" if row else "event_not_found")
                        _task_id_fallback["event_seq_domain"] = _fb_domain
                    else:
                        _task_id_fallback["status"] = "task_event_seq_missing"
                    if not row and (_fb_domain == "autopilot" or _fb_seq <= 0):
                        # 任务行的 seq 属 autopilot 高位域（或已缺 seq）时，
                        # 按 seq 域路由/agent_task_id 回链读执行记录，而不是二次查 live 表。
                        _ap_detail = _load_autopilot_execution_detail(
                            seq=_fb_seq if _fb_domain == "autopilot" else 0,
                            agent_task_id=task_id if _fb_seq <= 0 else "")
                        if _ap_detail:
                            _task_id_fallback["status"] = "resolved"
                            _task_id_fallback["event_seq_domain"] = "autopilot"
                            _task_id_fallback["resolved_seq"] = _ap_detail.get("seq") or _fb_seq
                            _ap_detail["task_id_fallback"] = _task_id_fallback
                            check_repo_access(user, _ap_detail.get("repo_key") or _fb_repo)
                            return _ap_detail
                        if _fb_domain == "autopilot":
                            _task_id_fallback["event_seq_domain"] = "autopilot"
        except HTTPException:
            raise
        except Exception as _fb_e:
            log.warning(f"events: detail task_id fallback failed seq={seq} task={task_id}: {_fb_e}")
            _task_id_fallback["status"] = "lookup_failed"

    if not row:
        from src.kernel.issue_ident import event_seq_domain
        _seq_domain = event_seq_domain(seq)
        _not_live = _seq_domain != "live"
        _reasons = ({"autopilot": ["autopilot_seq_not_in_live_domain"],
                     "none": ["seq_not_a_live_event_seq"]}
                    .get(_seq_domain, []))
        _detail = {"code": 404, "message": "事件未找到",
                   "seq_domain": _seq_domain,
                   "seq_domain_not_live": _not_live,
                   "seq_domain_not_live_reasons": _reasons}
        if _task_id_fallback is not None:
            _detail["task_id_fallback"] = _task_id_fallback
        raise HTTPException(status_code=404, detail=_detail)

    if row[1]:
        _enforce_repo_session_read_scope(user, [row[1] or ""])
        guard_repo_read(user, "repo.pipeline.read", row[1] or "")

    import json
    from src.kernel.repo_key import from_repo_key
    payload = {}
    try:
        payload = json.loads(row[9]) if row[9] else {}
    except Exception as e:
        log.debug(f"events: event payload decode failed row9_len={len(row[9]) if row[9] else 0}: {e}")

    _a2a_sha_echo = None
    try:
        from src.domains.runtime.engine.a2a_sha_authority import build_event_sha_echo
        _a2a_sha_echo = build_event_sha_echo(payload)
    except Exception as _sha_echo_e:
        log.warning(f"event detail a2a sha echo failed seq={seq}: {_sha_echo_e}")
    if isinstance(payload, dict) and isinstance(payload.get("attachments"), (list, tuple)):
        from src.kernel.time_utils import canonical_attachments
        payload = dict(payload)
        payload["attachments"] = canonical_attachments(payload["attachments"])

    from src.domains.runtime.event_store import get_agent_logs
    agent_logs, _agent_logs_truncated = get_agent_logs(
        seq, reader=lambda: runtime_read(_rt_db))

    _a2a_source_agent, _a2a_target_agent = "", ""
    if row[3] in ("a2a_event", "cross_scene_handoff"):
        from src.domains.runtime.a2a_event_identity import read_a2a_identity
        _a2a_source_agent, _a2a_target_agent = read_a2a_identity(payload, row[5])

    # 与 task detail 同口径收口嵌套 JSON 字符串——env 快照常以 JSON 字符串内嵌在
    # payload/agent_logs/result 里，只脱顶层键会把内层凭据原样回显。
    # 顶层键不动（事件契约字段），仅递归可结构化的字符串值；脱敏异常不得回吐明文。
    from src.domains.runtime.engine.env_extra_security import redact_nested_secrets
    try:
        payload = redact_nested_secrets(payload)
        agent_logs = redact_nested_secrets(agent_logs)
        _result_text = redact_nested_secrets(row[19] or "")
    except Exception as _rd_e:  # noqa: BLE001 - fail-closed：脱敏失败按空回显，不给明文
        log.warning(f"events: detail redaction failed seq={seq}: {_rd_e!r}")
        payload, agent_logs, _result_text = {}, [], ""

    result = {
        "seq": row[0],
        "seq_scope": "live",
        "repo_key": row[1] or "",
        "issue_id": row[2],
        "event_type": row[3],
        "source": row[4],
        "agent_type": row[5] or "",
        "title": resolve_event_title(row[3], row[6]),
        "actor": row[7] or "",
        "summary": row[8] or resolve_event_title(row[3], row[6]),
        "source_agent": _a2a_source_agent,
        "target_agent": _a2a_target_agent,
        "payload": payload,
        "status": row[10],
        "created_at": normalize_event_time(row[11]),
        "runtime": row[12] or "",
        "skill": row[13] or "",
        "exit_code": row[14],
        "duration": row[15],
        "agent_logs": agent_logs,
        "agent_logs_truncated": _agent_logs_truncated,
        "started_at": normalize_event_time(row[17] or ""),
        "completed_at": normalize_event_time(row[18] or ""),
        "result": _result_text,
        "scene_id": (row[21] if len(row) > 21 else "") or "",
    }
    try:
        from src.domains.runtime.engine.queue_timeline import build_timeline
        _task_row = None
        _first_msg = ""
        with runtime_read(_rt_db) as _cq:
            try:
                _cq.execute(
                    "SELECT id, status, created_at, "
                    "COALESCE(NULLIF(serial_wait_since,''),''), COALESCE(started_at,''), "
                    "COALESCE(completed_at,''), COALESCE(runtime_session_id,'') "
                    "FROM agent_tasks WHERE event_seq=? ORDER BY created_at DESC LIMIT 1",
                    (seq,))
                _task_row = _cq.fetchone()
            except Exception:
                _cq.execute(
                    "SELECT id, status, created_at, '', COALESCE(started_at,''), "
                    "COALESCE(completed_at,''), COALESCE(runtime_session_id,'') "
                    "FROM agent_tasks WHERE event_seq=? ORDER BY created_at DESC LIMIT 1",
                    (seq,))
                _task_row = _cq.fetchone()
            if _task_row:
                try:
                    _msg_row = _cq.execute(
                        "SELECT MIN(created_at) FROM task_messages WHERE task_id=?",
                        (_task_row[0],)).fetchone()
                    _first_msg = (_msg_row[0] if _msg_row else "") or ""
                except Exception:
                    _first_msg = ""
        if _task_row:
            result["queue_timeline"] = build_timeline(
                created_at=_task_row[2], serial_wait_since=_task_row[3],
                task_started_at=_task_row[4], completed_at=_task_row[5],
                first_message_at=_first_msg, status=_task_row[1] or "",
                event_started_at=row[17] or "", event_completed_at=row[18] or "",
                duration=row[15])
            result["queue_timeline"]["task_id"] = _task_row[0]
            result["queue_timeline"]["task_status"] = _task_row[1] or ""
        else:
            result["queue_timeline"] = build_timeline(
                event_started_at=row[17] or "", event_completed_at=row[18] or "",
                duration=row[15], status=row[10] or "")
        _qt = result["queue_timeline"] or {}
        result["enqueued_at"] = _qt.get("enqueued_at", "")
        result["task_started_at"] = _qt.get("task_started_at", "")
        result["queue_wait_seconds"] = _qt.get("queue_wait_seconds")
    except Exception as _qt_e:
        log.debug(f"event detail queue timeline skipped seq={seq}: {_qt_e!r}")
        result["queue_timeline"] = None
    if _a2a_sha_echo:
        result["a2a_sha_authority"] = _a2a_sha_echo
    if _task_id_fallback is not None:
        result["task_id_fallback"] = _task_id_fallback
    _failure_info = None
    _failure_idx = _col_names.index("failure_info") if "failure_info" in _col_names else -1
    if _has_failure_info and _failure_idx >= 0 and _failure_idx < len(row) and row[_failure_idx]:
        try:
            from src.domains.runtime.agents.failure_info import (
                failure_info_for_status)
            _failure_info = failure_info_for_status(
                row[10], row[_failure_idx]) or None
        except Exception:
            _failure_info = None
    result["failure_info"] = _failure_info
    result["completion_reason"] = (
        (_failure_info or {}).get("completion_reason", "")
        if isinstance(_failure_info, dict) else "")
    try:
        from src.domains.runtime.pipeline_status import attach_trace_origins_for
        attach_trace_origins_for(db, db_lock, [result],
                                 reader=lambda: runtime_read(_rt_db))
    except Exception as _trace_e:  # noqa: BLE001 - 展示增强，不得影响详情读取
        log.debug(f"event detail trace origins skipped seq={seq}: {_trace_e!r}")
    _skill_display_name = ""
    try:
        if row[13]:
            with runtime_read(_rt_db) as _c:
                _c.execute(
                    "SELECT display_name FROM skill WHERE skill_name=? AND is_active=1 AND scope='official'",
                    (row[13],))
                _sr = _c.fetchone()
            if _sr and _sr[0]:
                _skill_display_name = _sr[0]
    except Exception:
        pass
    result["skill_display_name"] = _skill_display_name
    _structured_raw = row[20] if len(row) > 20 else None
    _structured = None
    try:
        if _structured_raw:
            _parsed = json.loads(_structured_raw)
            if isinstance(_parsed, dict):
                _structured = _parsed
    except Exception:
        _structured = None
    if _structured is not None:
        result["archive"] = {
            "seq": row[0], "agent": row[5] or "",
            "event_type": row[3] or "", "status": row[10] or "",
            "runtime": row[12] or "", "skill": row[13] or "",
            "output": _structured,
            "logs": agent_logs or [],
        }
    try:
        agent_type = row[5] or ""
        repo_key = row[1] or ""
        issue_scope = (row[2] or "").strip()
        if issue_scope in ("", "#0", "0"):
            issue_scope = ""
        prev_seq = next_seq = None
        prev_agent = next_agent = ""
        nav_scope = "agent"
        with runtime_read(_rt_db) as c2:
            if issue_scope:
                nav_scope = "issue"
                _bare = issue_scope.lstrip("#")
                _keys = tuple(dict.fromkeys((issue_scope, "#" + _bare, _bare)))
                _phs = ",".join("?" for _ in _keys)
                c2.execute(
                    "SELECT seq, agent_type FROM events WHERE seq < ? AND repo_key=? "
                    f"AND issue_id IN ({_phs}) ORDER BY seq DESC LIMIT 1",
                    (seq, repo_key, *_keys))
                _r = c2.fetchone()
                if _r:
                    prev_seq, prev_agent = _r[0], _r[1] or ""
                c2.execute(
                    "SELECT seq, agent_type FROM events WHERE seq > ? AND repo_key=? "
                    f"AND issue_id IN ({_phs}) ORDER BY seq ASC LIMIT 1",
                    (seq, repo_key, *_keys))
                _r = c2.fetchone()
                if _r:
                    next_seq, next_agent = _r[0], _r[1] or ""
            else:
                c2.execute("SELECT MAX(seq) FROM events WHERE seq < ? AND agent_type=? AND repo_key=?", (seq, agent_type, repo_key))
                prev_seq = c2.fetchone()[0]
                c2.execute("SELECT MIN(seq) FROM events WHERE seq > ? AND agent_type=? AND repo_key=?", (seq, agent_type, repo_key))
                next_seq = c2.fetchone()[0]
        result["prev_seq"] = prev_seq if prev_seq else 0
        result["next_seq"] = next_seq if next_seq else 0
        result["prev_agent"] = prev_agent
        result["next_agent"] = next_agent
        result["nav_scope"] = nav_scope
        result["nav_issue_id"] = issue_scope
    except Exception:
        result["prev_seq"] = 0
        result["next_seq"] = 0
        result["prev_agent"] = ""
        result["next_agent"] = ""
        result["nav_scope"] = "agent"
        result["nav_issue_id"] = ""
    if "archive" not in result:
        try:
            import re as _re
            num = ""
            if row[2]:
                m = _re.search(r"(\d+)", str(row[2]))
                if m:
                    num = m.group(1)
            if num:
                from src.api.event_archive import load_event_json
                arch = load_event_json(row[1] or "", num)
                if arch:
                    for seg in arch.get("pipeline", []):
                        if seg.get("seq") == row[0]:
                            result["archive"] = seg
                            break
                    if "archive" not in result:
                        result["archive"] = arch
        except Exception:
            pass
    _attribution: dict = {}
    try:
        with runtime_read(_rt_db) as _ac:
            _attr = EventEngineAttribution(
                _ac,
                [{"seq": row[0], "repo_key": row[1] or "", "agent_type": row[5] or "",
                  "runtime": row[12] or "",
                  "scene_id": row[21] if len(row) > 21 else ""}])
            _attribution = _attr.resolve(row[0])
    except Exception:
        _attribution = {}
    engine_instance = _attribution.get("engine_instance", "")
    engine_device = _attribution.get("engine_device", "")
    engine_ip = _attribution.get("engine_ip", "")
    engine_name = _attribution.get("engine_name", "")
    runtime_id = _attribution.get("runtime_id") or 0
    result["engine_instance"] = engine_instance
    result["engine_device"] = engine_device
    result["engine_ip"] = engine_ip
    result["runtime_id"] = _attribution.get("runtime_id")
    result["engine_type"] = _attribution.get("engine_type", "")
    result["engine_pending"] = bool(_attribution.get("engine_pending"))

    engine_health = {"score": None, "total_tasks": 0, "failed_tasks": 0,
                     "consecutive_failures": 0, "heartbeat_alive": None}
    if runtime_id:
        try:
            from src.domains.runtime.engine.health_scorer import get_health_score
            hd = get_health_score(runtime_id)
            engine_health = {
                "score": hd.get("health_score"),
                "total_tasks": hd.get("total_tasks", 0),
                "failed_tasks": hd.get("failed_tasks", 0),
                "consecutive_failures": hd.get("consecutive_failures", 0),
                "heartbeat_alive": hd.get("heartbeat_alive"),
            }
        except Exception:
            pass
    result["engine_health"] = engine_health

    task_info = {"task_id": "", "task_status": "", "runtime_id": 0,
                 "runtime_session_id": "", "task_created_at": "", "task_started_at": "",
                 "task_completed_at": "", "task_errors": []}
    try:
        with runtime_read(_rt_db) as c4:
            _task_where = ["event_seq=?"]
            _task_params = [seq]
            if row[1]:
                _task_where.append("repo_key=?")
                _task_params.append(row[1])
            if row[5]:
                _task_where.append("agent_type=?")
                _task_params.append(row[5])
            c4.execute(
                "SELECT id, status, runtime_id, runtime_session_id, created_at, started_at, errors, "
                "completed_at FROM agent_tasks WHERE " + " AND ".join(_task_where)
                + " ORDER BY created_at DESC, id DESC LIMIT 1",
                tuple(_task_params))
            tr3 = c4.fetchone()
            if tr3:
                from src.domains.runtime.public import summarize_task_errors
                _task_errors = summarize_task_errors(tr3[6], limit=5)
                task_info = {
                    "task_id": tr3[0], "task_status": tr3[1], "runtime_id": tr3[2] or 0,
                    "runtime_session_id": tr3[3] or "", "task_created_at": tr3[4] or "",
                    "task_started_at": tr3[5] or "",
                    "task_completed_at": tr3[7] or "",
                    "task_errors": _task_errors,
                }
    except Exception:
        pass
    result["task"] = task_info
    result["task_id"] = task_info.get("task_id") or ""
    from src.domains.runtime.event_status import compose_status_fields
    _task_projection = None
    if task_info.get("task_id"):
        _task_projection = {
            "status": task_info.get("task_status") or "",
            "created_at": task_info.get("task_created_at") or "",
            "started_at": task_info.get("task_started_at") or "",
            "completed_at": task_info.get("task_completed_at") or "",
        }
    _status_projection = compose_status_fields(
        row[10], _task_projection,
        event_created_at=result.get("created_at") or "",
        event_started_at=result.get("started_at") or "",
        event_completed_at=result.get("completed_at") or "")
    result.update(_status_projection)
    task_info["task_status"] = _status_projection["task_status"]

    try:
        from src.domains.insight.public import task_model_summary
        _ms = task_model_summary(str(task_info.get("task_id") or ""),
                                 int(task_info.get("runtime_id") or 0))
    except Exception:
        _ms = {"model": "", "source": "unknown", "models": []}
    result["engine_model"] = _ms.get("model", "")
    result["engine_model_source"] = _ms.get("source", "unknown")
    result["engine_models"] = _ms.get("models", [])
    _engine_name = ""
    _rid_raw = task_info.get("runtime_id") or 0
    try:
        _rid = int(str(_rid_raw))
    except (TypeError, ValueError):
        _rid = 0
    try:
        with runtime_read(_rt_db) as c5:
            c5.execute("SELECT name FROM agent_runtimes WHERE id=?", (_rid,))
            r5 = c5.fetchone()
            _engine_name = (r5[0] if r5 else "") or ""
    except Exception as e:
        log.warning(f"event detail: runtime name query failed id={_rid}: {e}")
    _models = _ms.get("models") or []
    from src.domains.runtime.engine.model_state import engine_model_state as _engine_model_state
    result["engine_model_state"] = _engine_model_state(
        str(task_info.get("task_status") or ""),
        str(task_info.get("task_id") or ""),
        _models if isinstance(_models, list) else [],
        _engine_name,
        bool(_ms.get("usage_present")),
    )

    try:
        _ss_evt = {
            "seq": row[0], "repo_key": row[1] or "", "issue_id": row[2] or "",
            "event_type": row[3] or "", "actor": row[7] or "", "payload": payload,
        }
        _ss_block = _self_loop_block_info(_ss_evt)
        result["self_loop_blocked"] = bool(_ss_block.get("blocked"))
        result["self_loop_reason"] = _ss_block.get("reason", "") or ""
        result["self_service"] = _self_service_detail(seq, _ss_evt, user, _ss_block)
    except Exception as _ss_e:
        log.warning(f"[self-loop-clear] detail self_service assemble failed seq={seq}: {_ss_e}")
        result["self_loop_blocked"] = False
        result["self_loop_reason"] = ""
        result["self_service"] = {
            "action": _SELF_SERVICE_ACTION, "event_seq": seq, "allowed": False,
            "blocked": False, "reason_code": "", "requires_reason": True,
        }

    return result


def _redispatch_pool_columns(old: dict) -> tuple:
    """重派池列解析（Issue #1208 补漏，2026-11-18；uid 池 Issue #6903）。

    返回 6 元组 `(pool_engine_ids, pool_engine_uids, pool_selector, scene_id, scene_uid,
    scene_authoritative)`：前两列是要落库的互斥池列（`None` = 场景绑定全灭，调用方按
     fail-closed），后四列供调用方判定贴证闸门与报错文案。

    重派此前只重读场景 id 池、selector 走旧任务快照透传 —— 场景改过配置后两者不同源：
      · selector → id/uid 池：新 id 池 + 旧 selector 并存，claim 双闸门互斥，无人能认领；
      · id/uid 池 → selector：场景 id/uid 池空、旧快照 selector 也空 → 两列皆空，圈池退化成广播。
    本函数以「场景现行配置」为权威成对解析，未读到场景才回落快照，并交给
    engine_select.resolve_redispatch_pool 做三列互斥归一。

    快照只带 uid 池时先解析成健康引擎 id 镜像（uid 仍是绑定权威）；解析不到时按场景
    `strict_engine_binding` 决定 fail-closed 或显式降级广播（Issue ）。
    """
    repo_key = old.get("repo_key") or ""
    issue_id = old.get("issue_id") or ""
    agent_type = old.get("agent_type") or ""
    snapshot_ids = old.get("pool_engine_ids") or ""
    snapshot_uids = old.get("pool_engine_uids") or ""
    snapshot_sel = old.get("pool_selector") or ""
    from src.domains.runtime.engine.engine_select import (
        get_scene_engine_selector, get_scene_engine_uids, get_scene_pool_engine_ids,
        resolve_engine_uids_to_ids, resolve_redispatch_pool)
    scene_id, scene_uid = "", 0
    try:
        from src.api.session_store import get_issue_scene
        scene_id, scene_uid = get_issue_scene(repo_key, issue_id)
    except Exception as e:
        log.warning(f"[redispatch] pool columns: scene lookup failed for {repo_key}#{issue_id}: {e}")
    if scene_id:
        try:
            sel = get_scene_engine_selector(scene_id, agent_type, repo_key=repo_key, user_id=scene_uid)
            scene_uids = [] if (sel and (sel.get("tags") or [])) else \
                get_scene_engine_uids(scene_id, agent_type, repo_key=repo_key, user_id=scene_uid)
            ids = None if (sel and (sel.get("tags") or [])) else \
                get_scene_pool_engine_ids(scene_id, agent_type, repo_key=repo_key, user_id=scene_uid)
            ids, uids, sel = resolve_redispatch_pool(
                scene_authoritative=True, scene_engine_ids=ids, scene_selector=sel,
                scene_engine_uids=scene_uids,
                snapshot_engine_ids=snapshot_ids, snapshot_engine_uids=snapshot_uids,
                snapshot_selector=snapshot_sel)
            return _redispatch_private_pool_guard(
                repo_key, ids, uids, sel, scene_id, scene_uid, True,
                agent_type=agent_type)
        except Exception as e:
            log.warning(f"[redispatch] pool columns: scene={scene_id} read failed: {e}")
    ids, uids, sel = resolve_redispatch_pool(
        scene_authoritative=False, scene_engine_ids="", scene_selector=None,
        snapshot_engine_ids=snapshot_ids, snapshot_engine_uids=snapshot_uids,
        snapshot_selector=snapshot_sel)
    if not (ids or "").strip() and (uids or "").strip():
        _mirror = resolve_engine_uids_to_ids(uids, repo_key)
        if _mirror:
            ids = _mirror
        else:
            try:
                from src.domains.runtime.engine.engine_select import (
                    get_scene_strict_engine_binding)
                _strict = get_scene_strict_engine_binding(
                    scene_id, agent_type, repo_key=repo_key, user_id=scene_uid)
            except Exception:
                _strict = False
            if _strict:
                log.warning(f"[redispatch] strict binding: snapshot uid pool {uids} "
                            f"unresolvable for {repo_key}/{agent_type}; fail-closed")
                return None, "", "", scene_id, scene_uid, False
            log.warning(f"[redispatch] snapshot uid pool {uids} has no healthy engine "
                        f"for {repo_key}/{agent_type}; degrading to broadcast "
                        f"(explicit binding_source=degraded_broadcast)")
            uids = ""
    return _redispatch_private_pool_guard(
        repo_key, ids, uids, sel, scene_id, scene_uid, False,
        agent_type=agent_type)


def _redispatch_private_pool_guard(repo_key, ids, uids, sel, scene_id, scene_uid,
                                   authoritative, *, agent_type: str = ""):
    if not repo_key or ids is None:
        return ids, uids, sel, scene_id, scene_uid, authoritative
    from src.domains.runtime.engine.repo_dispatch_policy import (
        REASON_PRIVATE_REPO_UNBOUND,
        private_repo_pool_for_scene,
        repo_is_private,
    )
    if not repo_is_private(repo_key):
        return ids, uids, sel, scene_id, scene_uid, authoritative
    _has_ids = (ids or "").strip() not in ("", "[]")
    if not _has_ids:
        if not (sel or "").strip():
            log.warning(f"[redispatch] private repo {repo_key} has no Loop dedicated "
                        f"engine pool, refuse public worker fallback "
                        f"(reason_code={REASON_PRIVATE_REPO_UNBOUND})")
            return None, "", sel, scene_id, scene_uid, authoritative
        return ids, uids, sel, scene_id, scene_uid, authoritative
    import json as _pool_json
    try:
        _parsed = _pool_json.loads(ids) if isinstance(ids, str) else list(ids or [])
        _requested = [int(x) for x in _parsed if str(x).strip()]
    except Exception as e:
        log.warning(f"[redispatch] private repo {repo_key} pool snapshot parse failed: {e}; "
                    f"refuse public worker fallback (reason_code={REASON_PRIVATE_REPO_UNBOUND})")
        return None, "", sel, scene_id, scene_uid, authoritative
    _allowed, _reason, _dropped = private_repo_pool_for_scene(
        _requested, repo_key, scene_id=scene_id, scene_uid=scene_uid,
        user_id=scene_uid, agent_type=agent_type,
        log_fn=log.warning, context="[redispatch]")
    if not _allowed:
        log.warning(f"[redispatch] private repo {repo_key} pool {_requested} has no "
                    f"authorized dedicated workagent, refuse public worker fallback "
                    f"(reason_code={_reason})")
        return None, "", sel, scene_id, scene_uid, authoritative
    if len(_allowed) != len(_requested):
        log.warning(f"[redispatch] private repo {repo_key} pool filtered "
                    f"requested={_requested} allowed={_allowed} dropped={_dropped}")
        uids = ""
    return _pool_json.dumps(_allowed), uids, sel, scene_id, scene_uid, authoritative


def _redispatch_selector_zero_hit(pool_selector, agent_type: str,
                                  repo_key: str = "", user_id: int = 0, *,
                                  scene_id: str = "") -> str:
    """selector 轨的入队前零命中校验（与首次派发 `_scene_pool_gate` 同尺）。

    首次派发走 `_scene_pool_gate` → `selector_enqueue_failure_reason`：零命中**不入队**，
    事件立即 failed（配置死/瞬时死文案分流）。重派此前没有这道闸：selector 模式照样
    `runtime_id=0` 入队，任务 queued 挂到 `_check_stale_queued_tasks` 120s 才判死——与
    「SRE 按引擎指定时空绑定立即 fail-closed」不同尺，也与首次派发不同尺。

    返回 "" = 有健康命中引擎（可入队）；非空 = 人话原因（调用方不入队 + 事件 failed + 409）。
    判据/文案复用 `selector_enqueue_failure_reason`，不在本处另写一套（防双尺漂移）。
    """
    import json as _json_zh
    from src.domains.runtime.engine.repo_dispatch_policy import (
        REASON_PRIVATE_REPO_UNAVAILABLE,
        repo_is_private,
    )
    _private_repo = bool(repo_key and repo_is_private(repo_key))
    sel = pool_selector
    if isinstance(sel, str):
        try:
            sel = _json_zh.loads(sel) if sel.strip() else {}
        except Exception as e:
            log.warning(f"[redispatch] selector config parse failed for "
                        f"{repo_key}/{agent_type}: {e}")
            if _private_repo:
                return (f"selector 配置解析失败，拒绝入队"
                        f"（reason_code={REASON_PRIVATE_REPO_UNAVAILABLE}）")
            return ""
    if not isinstance(sel, dict):
        if _private_repo:
            return (f"selector 配置格式非法，拒绝入队"
                    f"（reason_code={REASON_PRIVATE_REPO_UNAVAILABLE}）")
        return ""
    if not (sel.get("tags") or []):
        return ""
    try:
        from src.domains.runtime.engine.engine_select import selector_enqueue_failure_reason
        return selector_enqueue_failure_reason(
            sel, agent_type, repo_key=repo_key, user_id=user_id,
            scene_id=scene_id, enforce_loop=True) or ""
    except Exception as e:
        log.warning(f"[redispatch] selector zero-hit check failed for {repo_key}/{agent_type}: {e}")
        if _private_repo:
            return (f"selector 零命中校验异常，拒绝入队"
                    f"（reason_code={REASON_PRIVATE_REPO_UNAVAILABLE}）")
        return ""


def _redispatch_pool_log_line(old: dict, pool_selector, pool_ids, scene_id) -> str:
    scene = scene_id or "-"
    if (pool_selector or "").strip():
        snapshot_ids = (old.get("pool_engine_ids") or "").strip()
        if snapshot_ids not in ("", "[]"):
            return (f"scene {scene} is selector mode, "
                    f"pool_engine_ids cleared (was {old.get('pool_engine_ids')})")
        return f"scene {scene} is selector mode, no snapshot pool_engine_ids to clear"
    if (pool_ids or "").strip() not in ("", "[]") and (old.get("pool_selector") or "").strip():
        return (f"scene {scene} is engine-list mode, "
                f"stale pool_selector dropped (three-column exclusivity)")
    return ""


def _redispatch_claims_by_pool(pool_selector, pool_ids, scene_authoritative: bool,
                               plugin_mode: bool) -> bool:
    """重派任务是否只能由「生效池」圈定认领（Issue #1208 补漏·第二轮）。

    两条轨道同一把尺：生效 selector 非空 → claim 侧 `_selector_guard_blocks` 圈池；场景权威
    且 id/uid 池非空 + 插件模式（池任务可广播）→ claim 侧 `pool_engine_ids` 名单守卫圈池。
    命中即表示任务不能进「无圈池的贴证链」——`old.runtime_id` / session 主引擎 / `pick_engine`
    都会把 runtime_id 钉到某个具体引擎上；一旦该引擎不在生效池内，名单守卫 fail-closed、其它
    引擎又认领不了 `runtime_id>0` 的任务 → 重派任务卡死、事件长挂 running。所以命中时先把
    `runtime_id` 归零（池任务广播语义），id 池轨再由  的 tag-SQL 在**池名单内**定向贴证。

    判定只看**解析后的生效值**（`_loop_pool_selector` / 场景权威的 `_loop_pool_ids`），禁止再看旧任务
    快照 `old.get("pool_selector")`：场景改过模式后快照与生效模式不同源，按旧键判定会把
    「绑定引擎 → 按标签」（快照 selector 空 → 三条闸门全放行 → 被贴证）与「按标签 → 绑定引擎」
    （快照 selector 非空 → 三条闸门全跳过 → 沿用旧 runtime_id）两个方向整条放行。
    """
    if (pool_selector or "").strip():
        return True
    if not plugin_mode or not scene_authoritative:
        return False
    if not pool_ids:
        return False
    try:
        import json as _json_pp
        return bool(_json_pp.loads(pool_ids)) if isinstance(pool_ids, str) else bool(pool_ids)
    except Exception:
        return False


@router.post("/{seq}/terminate", operation_id="events_terminate", summary="Terminate event", description="Forcefully terminates a running event task. Worker mode cancels the task (cancelled); direct mode fail_task + cancels the subprocess. The event is marked failed.")
@audited
def terminate_event(seq: int, user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db_lock
    db = _rt_db
    from src.domains.runtime.event_store import update_event_status

    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, repo_key FROM events WHERE seq=?", (seq,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "事件不存在"})
    evt_status = row[0]
    from src.api.deps import check_repo_write_access
    check_repo_write_access(user, row[1] or "", "repo.task.cancel")

    if evt_status not in ('pending', 'running', 'dispatched'):
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"事件状态为 {evt_status}，无法终止"})

    task_id = ""
    try:
        with db_lock:
            c2 = db.cursor()
            c2.execute("SELECT id FROM agent_tasks WHERE event_seq=? ORDER BY created_at DESC LIMIT 1", (seq,))
            tr = c2.fetchone()
            if tr:
                task_id = tr[0]
    except Exception as _swallow_e:
        log.warning(f"terminate_event: swallowed exception: {_swallow_e}")
        _record_swallowed("events.terminate_event")

    cancelled = False
    _event_status = "failed"
    _converged = False
    if task_id:
        try:
            from src.domains.runtime.engine.service import (
                get_task, cancel_task, fail_task, converge_event_to_task,
                runtime_execution_kind, EXEC_MODE_REMOTE, TASK_TERMINAL_STATUSES,
            )
            _task = get_task(task_id)
            _task_status = str((_task or {}).get("status") or "")
            _is_worker = (
                _task
                and runtime_execution_kind(_task.get("runtime_id") or 0) == EXEC_MODE_REMOTE
            )
            if _task_status in TASK_TERMINAL_STATUSES:
                _converged = True
                try:
                    _conv = converge_event_to_task(task_id)
                    _event_status = str(_conv.get("event_status_after")
                                        or _task_status or "failed")
                    log.info(f"Event terminate: seq={seq} task={task_id} terminal "
                             f"({_task_status}); converged event -> {_event_status}")
                except Exception as _ce:
                    _event_status = _task_status
                    log.warning(f"Event terminate: converge terminal task {task_id} "
                                f"failed: {_ce}")
            elif _is_worker:
                if _task.get("event_seq"):
                    try:
                        from datetime import datetime, timezone
                        from src.domains.runtime.event_store import update_event_complete
                        from src.api.event_archive import finalize_event_archive
                        from src.domains.mgmt.public import get_task_token as _get_task_token
                        finalize_event_archive(
                            _task.get("repo_key", ""), _task["event_seq"], "cancelled",
                            exit_code=-1,
                            tokens=[_get_task_token(_task)],
                            issue_num_hint=_task.get("issue_id") or "",
                        )
                        update_event_complete(
                            _task["event_seq"], "cancelled", exit_code=-1,
                            completed_at=datetime.now(timezone.utc).isoformat(),
                            result="用户手动终止",
                        )
                    except Exception as e:
                        log.warning(f"Event terminate: worker cancel event finalize failed: {e}")
                cancel_task(task_id)
                cancelled = True
                log.info(f"Event terminate: seq={seq} task={task_id} cancelled via cancel_task (worker mode)")
            else:
                fail_task(task_id, "用户手动终止")
                cancelled = True
                log.info(f"Event terminate: seq={seq} task={task_id} failed via fail_task (direct mode)")
        except Exception as e:
            log.warning(f"Event terminate: task cancel/fail failed: {e}")

    if not _converged:
        try:
            from src.domains.runtime.pipeline.event_pipeline import cancel_direct_task
            dc = cancel_direct_task(seq)
            if dc:
                cancelled = True
                log.info(f"Event terminate: seq={seq} direct cancel={dc}")
        except Exception as e:
            log.warning(f"Event terminate: cancel_direct_task failed: {e}")

    if not _converged:
        try:
            from src.domains.runtime.agents.failure_info import build_failure_info
            _terminate_reason = "用户手动终止事件（terminate）"
            update_event_status(
                seq, "failed", result=_terminate_reason,
                failure_info=build_failure_info(
                    error_type="CancelledByUser", phase="cancelled",
                    message=_terminate_reason))
        except Exception as e:
            log.warning(f"Event terminate: update_event_status failed: {e}")

    _audit_admin_action(row[1] or "", seq, "terminate", user, task_id=task_id)

    return {"message": f"事件 {seq} 终止请求已发送", "cancelled": cancelled,
            "event_status": _event_status}


def _mark_event_redispatched(seq: int, new_seq, channel: str):
    """Issue #600：重派接管后原事件标记为 cancelled（被新事件取代），而非 failed。

    failed 属于失败终态，会永久残留为流水线卡片的红色失败段（重派成功后旧失败
    仍未被覆盖）。cancelled 语义为「已被新 seq 接管」，不参与 any_failed 聚合，
    流水线节点状态随新事件（同 agent 最新 seq）刷新。经 reset_event_terminal
    重置后写入，绕开终态保护，与既有 redispatch 语义一致。
    """
    from src.domains.runtime.event_store import reset_event_terminal, update_event_complete
    reset_event_terminal(seq)
    _ref = f" 新 seq={new_seq} 接管" if new_seq else " 无新事件接管"
    update_event_complete(
        seq, "cancelled", exit_code=None,
        result=f"事件已重新派发（{channel}{_ref}，原事件已取消）")


def _mark_reissue_success(seq: int) -> None:
    try:
        from src.domains.runtime.event_store import mark_event_reissue
        mark_event_reissue(seq, True)
    except Exception as _ri:
        log.warning(f"[redispatch] seq={seq} mark_event_reissue failed: {_ri}")


def _redispatch_success(task_id, event_seq, token_reissued=None, prior_task=None, **extra) -> dict:
    resp = {"status": "redispatched", "task_id": task_id, "event_seq": event_seq,
            "reissue": True}
    if token_reissued is not None:
        resp["token_reissued"] = bool(token_reissued)
    resp.update(extra)
    try:
        _rid_seq = int(event_seq or 0)
        _ev = _load_event(_rid_seq) if _rid_seq else None
        if _ev:
            from src.domains.runtime.issues_center import resume_issue_from_failed
            resume_issue_from_failed(_ev.get("repo_key") or "", _ev.get("issue_id") or "")
    except Exception as _rfe:
        log.warning(f"[redispatch] issue failed->processing resume failed seq={event_seq}: {_rfe}")
    if task_id:
        try:
            from src.domains.runtime.engine.service import get_task as _get_task
            from src.domains.runtime.engine.stall_observe import (
                build_retry_preview, record_observability_timeline, EVENT_TYPE_RETRY)
            _t = prior_task or _get_task(task_id)
            if _t:
                resp["retry_preview"] = build_retry_preview(_t, new_task_id=str(task_id))
                try:
                    _evt = _load_event(event_seq) or {}
                except Exception:
                    _evt = {}
                _rk = str(_evt.get("repo_key") or _t.get("repo_key") or "")
                if _rk:
                    record_observability_timeline(
                        repo_key=_rk, issue_id=str(_evt.get("issue_id") or ""),
                        agent_type=str(_evt.get("agent_type")
                                       or _t.get("agent_type") or ""),
                        event_type=EVENT_TYPE_RETRY,
                        summary=(f"人工重派：seq={event_seq} → 任务 "
                                 f"{resp['retry_preview']['redo']['task_id']}"),
                        payload={"event_seq": event_seq, "task_id": str(task_id),
                                 "prior_task_id": str(_t.get("id") or "")},
                        idempotency_key=resp["retry_preview"]["idempotency_key"],
                        status="running")
        except Exception as _rpe:
            log.warning(f"[redispatch] retry preview build failed task={task_id}: {_rpe}")
    return resp


_REDISPATCH_REPLAY_TTL = 30.0
_REDISPATCH_REPLAY_MAX = 256
_redispatch_replay: dict[int, tuple[float, int, object]] = {}
_REDISPATCH_REPLAY_STATUSES = (422, 502, 503)


def _redispatch_replay_lookup(seq: int, local_only: bool = False):
    if not seq:
        return None
    try:
        from src.domains.mgmt.public import get_meta_value
        last = get_meta_value(f"redispatch:{seq}") or ""
    except Exception:
        return None
    if not last:
        return None
    import time as _time
    try:
        if _time.time() - float(last) >= _REDISPATCH_REPLAY_TTL:
            return None
    except (TypeError, ValueError):
        return None
    hit = _redispatch_replay.get(int(seq))
    if not hit:
        return None
    expires, code, body = hit
    if _time.time() >= expires:
        _redispatch_replay.pop(int(seq), None)
        return None
    return code, body


def _redispatch_replay_store(seq: int, status_code: int, body, local_only: bool = False):
    if not seq:
        return
    import time as _time
    now = _time.time()
    if len(_redispatch_replay) >= _REDISPATCH_REPLAY_MAX:
        for _k in list(_redispatch_replay.keys())[: _REDISPATCH_REPLAY_MAX // 2]:
            _redispatch_replay.pop(_k, None)
    _redispatch_replay[int(seq)] = (now + _REDISPATCH_REPLAY_TTL, int(status_code), body)
    try:
        from src.domains.mgmt.public import set_meta_value
        set_meta_value(f"redispatch:{seq}", str(now))
    except Exception as _e:
        log.debug(f"[redispatch] seq={seq} replay meta write skipped: {_e}")


def _redispatch_log_failure(seq: int, detail) -> None:
    if not seq:
        return
    if isinstance(detail, dict):
        reason = str(detail.get("reason") or detail.get("message") or "")
        cand = str(detail.get("candidate_base_url") or "")
        up = detail.get("upstream_status") or 0
        try:
            from src.kernel.prompt_builder import format_base_url_candidates
            cands = format_base_url_candidates("/api/a2a")
        except Exception:
            cands = ""
        log.warning(f"[redispatch] seq={seq} failed: {reason} "
                    f"(candidate_base_url={cand or '-'}, upstream_status={up}); {cands}")
    else:
        log.warning(f"[redispatch] seq={seq} failed: {str(detail)[:300]}")


def _redispatch_audit_fields(detail) -> dict:
    if not isinstance(detail, dict):
        return {"dispatch": "failed", "reason": str(detail)[:200]}
    fields = {"dispatch": "failed"}
    reason = detail.get("reason") or detail.get("message") or ""
    if reason:
        fields["reason"] = str(reason)[:300]
    if detail.get("candidate_base_url"):
        fields["candidate_base_url"] = str(detail["candidate_base_url"]).rstrip("/")[:300]
    if detail.get("source"):
        fields["base_source"] = str(detail["source"])[:64]
    if detail.get("upstream_status"):
        fields["upstream_status"] = int(detail["upstream_status"])
    return fields


REDISPATCH_409_METRIC = "grape_redispatch_409_total"
REDISPATCH_409_FALLBACK_ERROR_CODE = "UNCLASSIFIED"
REDISPATCH_409_STORM_WINDOW_SECONDS = 60.0
REDISPATCH_409_STORM_THRESHOLD = 3
REDISPATCH_409_DEDUPER_MAX_KEYS = 1024
_REDISPATCH_409_CODE_RE = re.compile(r"^[A-Z0-9_]{1,64}$")


def _ensure_redispatch_409_counter():
    try:
        from src.domains.insight import public as _obs_public
        registry = _obs_public.prometheus_registry()
    except Exception as e:
        log.warning(f"redispatch 409 counter unavailable: "
                    f"{type(e).__name__}: {e}")
        return None
    existing = getattr(registry, "_names_to_collectors", {}).get(
        REDISPATCH_409_METRIC)
    if existing is not None:
        return existing
    try:
        from prometheus_client import Counter as _Redispatch409Counter
        return _Redispatch409Counter(
            REDISPATCH_409_METRIC,
            "Redispatch 409 failures by normalized error_code "
            "(seq is never a label; per-seq storms are folded into a WARNING window).",
            ["error_code"], registry=registry)
    except Exception as _metric_e:
        log.warning(f"redispatch 409 counter unavailable: "
                    f"{type(_metric_e).__name__}: {_metric_e}")
        return None


redispatch_409_total = _ensure_redispatch_409_counter()
_redispatch_409_deduper = WindowDeduper(
    window_seconds=REDISPATCH_409_STORM_WINDOW_SECONDS,
    max_keys=REDISPATCH_409_DEDUPER_MAX_KEYS)
_redispatch_409_lock = threading.Lock()
_redispatch_409_warned_windows: dict[str, float] = {}


def _redispatch_409_error_code(detail) -> str:
    if isinstance(detail, dict):
        raw = detail.get("error_code")
        if isinstance(raw, str):
            code = raw.strip().upper()
            if _REDISPATCH_409_CODE_RE.match(code):
                return code
    return REDISPATCH_409_FALLBACK_ERROR_CODE


def _redispatch_409_inc(error_code: str) -> None:
    global redispatch_409_total
    try:
        counter = redispatch_409_total
        if counter is None:
            counter = redispatch_409_total = _ensure_redispatch_409_counter()
        if counter is None:
            return
        counter.labels(error_code=error_code).inc()
    except Exception:
        pass


def _redispatch_409_note_storm(seq: int, error_code: str) -> None:
    key = str(seq)
    with _redispatch_409_lock:
        decision = _redispatch_409_deduper.note(key)
        count = 1 if decision.emit_full else decision.folded + 1
        if count < REDISPATCH_409_STORM_THRESHOLD:
            return
        if _redispatch_409_warned_windows.get(key) == decision.window_start:
            return
        _redispatch_409_warned_windows[key] = decision.window_start
        if len(_redispatch_409_warned_windows) > REDISPATCH_409_DEDUPER_MAX_KEYS:
            active = set(_redispatch_409_deduper.active_keys())
            for stale in [k for k in _redispatch_409_warned_windows if k not in active]:
                _redispatch_409_warned_windows.pop(stale, None)
    log.warning(f"[redispatch] 409-storm seq={seq} error_code={error_code} "
                f"count={count} window={int(REDISPATCH_409_STORM_WINDOW_SECONDS)}s "
                f"threshold={REDISPATCH_409_STORM_THRESHOLD}")


def _record_redispatch_409(seq: int, detail) -> None:
    error_code = _redispatch_409_error_code(detail)
    _redispatch_409_inc(error_code)
    _redispatch_409_note_storm(seq, error_code)


PIPELINE_EVENT_EMIT_FAIL_METRIC = "grape_pipeline_event_emit_fail_total"

PIPELINE_EVENT_EMIT_FAIL_REASONS = ("no_running_loop", "emit_error")


def _ensure_emit_fail_counter():
    try:
        from src.domains.insight import public as _obs_public
        registry = _obs_public.prometheus_registry()
    except Exception as e:
        log.warning(f"pipeline event emit counter unavailable: "
                    f"{type(e).__name__}: {e}")
        return None
    existing = getattr(registry, "_names_to_collectors", {}).get(
        PIPELINE_EVENT_EMIT_FAIL_METRIC)
    if existing is not None:
        return existing
    try:
        from prometheus_client import Counter as _PluginEmitCounter
        return _PluginEmitCounter(
            PIPELINE_EVENT_EMIT_FAIL_METRIC,
            "Redispatch plugin event (pipeline/node/requeued) emit failures by reason: "
            "no_running_loop = no loop available to deliver the coroutine, "
            "emit_error = event bus emit raised.",
            ["reason"], registry=registry)
    except Exception as _emit_metric_e:
        log.warning(f"pipeline event emit counter unavailable: "
                    f"{type(_emit_metric_e).__name__}: {_emit_metric_e}")
        return None


pipeline_event_emit_fail_total = _ensure_emit_fail_counter()


_PLUGIN_MAIN_LOOP = None


def _capture_plugin_main_loop() -> None:
    global _PLUGIN_MAIN_LOOP
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _PLUGIN_MAIN_LOOP is not loop:
        _PLUGIN_MAIN_LOOP = loop


def _plugin_main_loop():
    loop = _PLUGIN_MAIN_LOOP
    if loop is not None and loop.is_running() and not loop.is_closed():
        return loop
    try:
        from src import api as _api_pkg
        _bm = getattr(getattr(_api_pkg, "main", None), "bot_manager", None)
    except Exception:
        return None
    loop = getattr(_bm, "loop", None)
    if loop is not None and loop.is_running() and not loop.is_closed():
        return loop
    return None


def _plugin_emit_fail(reason: str) -> None:
    global pipeline_event_emit_fail_total
    _reason = (reason or "").strip().lower()
    if _reason not in PIPELINE_EVENT_EMIT_FAIL_REASONS:
        _reason = "emit_error"
    try:
        counter = pipeline_event_emit_fail_total
        if counter is None:
            counter = pipeline_event_emit_fail_total = _ensure_emit_fail_counter()
        if counter is None:
            return
        counter.labels(reason=_reason).inc()
    except Exception:
        pass


def _emit_redispatch_plugin_event(bus, event, *, seq: int, task_id: str = "",
                                  repo_key: str = "", issue_id: str = "",
                                  agent_type: str = "") -> bool:
    fields = (f"seq={seq} task_id={task_id or '-'} repo_key={repo_key or '-'} "
              f"issue_id={issue_id or '-'} agent_type={agent_type or '-'}")

    def _fail(reason: str, exc) -> bool:
        _plugin_emit_fail(reason)
        log.warning(f"[redispatch] plugin event emit failed: {type(exc).__name__}: {exc} "
                    f"reason={reason} {fields}")
        return False

    def _reap(fut) -> None:
        if fut.cancelled():
            return
        try:
            exc = fut.exception()
        except Exception:
            return
        if exc is not None:
            _plugin_emit_fail("emit_error")
            log.warning(f"[redispatch] plugin event emit failed: "
                        f"{type(exc).__name__}: {exc} reason=emit_error (async) {fields}")

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop is not None:
        coro = bus.emit(event)
        try:
            task = loop.create_task(coro)
        except Exception as e:
            coro.close()
            return _fail("no_running_loop", e)
        task.add_done_callback(_reap)
        return True

    main_loop = _plugin_main_loop()
    if main_loop is not None:
        coro = bus.emit(event)
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, main_loop)
        except Exception as e:
            coro.close()
            return _fail("no_running_loop", e)
        fut.add_done_callback(_reap)
        return True

    try:
        asyncio.run(bus.emit(event))
    except Exception as e:
        return _fail("emit_error", e)
    return True


class RedispatchBody(BaseModel):
    clear_self_loop: bool = False
    reason: str = ""


def _worker_session_event_related(task_id: str, seq: int, evt: dict) -> bool:
    if not task_id:
        return False
    try:
        with runtime_read(_rt_db) as c:
            c.execute("SELECT event_seq FROM agent_tasks WHERE id=? LIMIT 1", (task_id,))
            row = c.fetchone()
    except Exception as e:
        log.warning(f"[redispatch] worker session task lookup failed task={task_id}: {e}")
        return False
    try:
        caller_seq = int(row[0] or 0) if row else 0
    except (TypeError, ValueError):
        caller_seq = 0
    if caller_seq <= 0:
        return False
    if caller_seq == int(seq or 0):
        return True
    from src.domains.runtime.event_store import a2a_event_round
    payload = (evt or {}).get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload or "{}")
        except Exception:
            payload = {}
    return a2a_event_round(payload) == caller_seq


def _worker_redispatch_forbidden(error_code: str, message: str) -> HTTPException:
    return HTTPException(status_code=403, detail={
        "code": 403, "error_code": error_code, "message": message})


def _worker_redispatch_guard(seq: int, user: dict, *, clear_self_loop: bool = False) -> None:
    from src.api.auth_caps import (
        bound_repo_key, is_worker_session, session_can_write_repo,
    )
    if not is_worker_session(user):
        return
    if clear_self_loop:
        raise _worker_redispatch_forbidden(
            "WORKER_REDISPATCH_USER_ONLY",
            "worker session cannot clear self-loop markers; use user credentials")
    session_key = str((user or {}).get("session_key") or "").strip()
    if not session_key:
        raise _worker_redispatch_forbidden(
            "WORKER_REDISPATCH_FORBIDDEN",
            "worker session token has no session binding")
    if not bound_repo_key(user):
        raise _worker_redispatch_forbidden(
            "WORKER_REDISPATCH_REPO_MISSING",
            "worker session token has no repository scope")
    evt = _load_event(seq)
    if not session_can_write_repo(user, str(evt.get("repo_key") or "")):
        raise _worker_redispatch_forbidden(
            "WORKER_REDISPATCH_REPO_FORBIDDEN",
            "worker session may only redispatch events in its bound repository")
    if not _worker_session_event_related(session_key, seq, evt):
        raise _worker_redispatch_forbidden(
            "WORKER_REDISPATCH_FORBIDDEN",
            "worker session may only redispatch events related to its own session")


def _run_redispatch(seq: int, *, local_only: bool, user: dict, skip_debounce: bool,
                    clear_self_loop: bool = False, reason: str = "",
                    refresh_binding: bool = True):
    """重派公共执行体（公共路由 / 内部通道共用）：回放 → 执行 → 单点审计 + 单点日志。

    Issue ：受控清除并重派（clear_self_loop=True）必须跳过 30s 回放缓存——否则
    普通重派刚被 409 拦截并写入回放缓存，owner 30s 内的清除请求会直接回放旧 409，
    清除分支根本执行不到。清除动作也不写回放缓存，避免把 409/403 结论缓存给后续调用。
    """
    _worker_redispatch_guard(seq, user, clear_self_loop=clear_self_loop)
    if not skip_debounce and not clear_self_loop:
        _replay = _redispatch_replay_lookup(seq, local_only=local_only)
        if _replay:
            _code, _body = _replay
            if _code >= 400:
                raise HTTPException(status_code=_code, detail=_body)
            return _body
    _repo_key = ""
    try:
        _repo_key = _redispatch_audit_repo_key(seq)
        if clear_self_loop:
            _event_kwargs = dict(seq=seq, local_only=local_only, user=user,
                                 skip_debounce=True, clear_self_loop=True,
                                 reason=reason, refresh_binding=refresh_binding)
        else:
            _event_kwargs = dict(seq=seq, local_only=local_only, user=user,
                                 skip_debounce=skip_debounce,
                                 refresh_binding=refresh_binding)
        _result = _redispatch_event(**_event_kwargs)
    except HTTPException as _he:
        _detail = _he.detail
        _audit_admin_action(_repo_key or _redispatch_audit_repo_key(seq), seq,
                            "redispatch_failed", user,
                            error=str(_detail)[:200],
                            extra=_redispatch_audit_fields(_detail))
        if (_he.status_code in _REDISPATCH_REPLAY_STATUSES and not skip_debounce
                and not clear_self_loop):
            _redispatch_replay_store(seq, _he.status_code, _detail, local_only=local_only)
            _redispatch_log_failure(seq, _detail)
        raise
    except Exception as _e:
        _detail = {"code": 500, "message": f"重派异常: {type(_e).__name__}: {str(_e)[:200]}",
                   "reason": f"重派内部异常：{type(_e).__name__}: {str(_e)[:200]}"}
        _audit_admin_action(_repo_key or _redispatch_audit_repo_key(seq), seq,
                            "redispatch_failed", user,
                            error=str(_detail["message"])[:200],
                            extra=_redispatch_audit_fields(_detail))
        if not skip_debounce and not clear_self_loop:
            _redispatch_replay_store(seq, 500, _detail, local_only=local_only)
            _redispatch_log_failure(seq, _detail)
        raise HTTPException(status_code=500, detail=_detail) from _e
    if clear_self_loop:
        _cleared = _finalize_self_loop_clear(seq, user, reason)
        if _cleared and isinstance(_result, dict):
            _result = {**_result, "self_loop_cleared": _cleared}
    _audit_admin_action(_repo_key or _redispatch_audit_repo_key(seq), seq,
                        "redispatch", user,
                        task_id=str((_result or {}).get("task_id") or ""),
                        extra={"dispatch": "ok"})
    if not skip_debounce and not clear_self_loop:
        _redispatch_replay_store(seq, 200, _result, local_only=local_only)
    return _result


def _guard_trace_target(seq: int) -> None:
    """留痕事件不是执行载体：重派 / A2A 目标必须是真正的事件行。

    前端已隐藏这两个入口，但接口语义必须自己守：否则 CLI / 脚本 / 旧缓存 chunk
    对留痕 seq 建任务，会把任务挂到留痕行而不是原事件（QA  F-2）。
    """
    from src.domains.runtime.pipeline_status import is_system_trace_event, trace_origin_resolver
    from src.kernel.session_manager import db_lock
    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT event_type, source, actor FROM events WHERE seq=?", (seq,))
        row = c.fetchone()
    if not row:
        return
    if not is_system_trace_event({"event_type": row[0], "source": row[1], "actor": row[2]}):
        return
    origin = 0
    try:
        _meta = trace_origin_resolver(_rt_db, db_lock)([seq]) or {}
        origin = int((_meta.get(seq) or {}).get("origin") or 0)
    except Exception:
        origin = 0
    raise HTTPException(status_code=409, detail={
        "code": 409,
        "error_code": "TRACE_EVENT_NOT_EXECUTABLE",
        "message": "该事件是系统留痕（重派/停滞/阻塞），没有任务可重派；请在原事件上操作",
        "origin_event_seq": origin,
    })


@router.post("/{seq}/redispatch", operation_id="events_redispatch", summary="Redispatch event", description="Manually redispatches an event task (for tasks stuck running>10min or failed). Non-terminal tasks are requeued; terminal/missing tasks are marked failed and re-enqueued. local_only forces the original runtime.")
@audited
def redispatch_event(seq: int, local_only: bool = False, refresh_binding: bool = True,
                     body: RedispatchBody | None = None,
                     user: dict = Depends(require_runtime_read)):
    """手动重新派发事件任务（卡死 running>10min / failed 时人工收敛）。

    见 event-redispatch-design.md §4.1.2：
    - 关联任务非终态（dispatched/running）→ requeue 置回 queued；
    - 关联任务终态/缺失（含事件 failed）→ 复用原 task 快照参数重新 enqueue_task；
    - 事件状态回写 running。30s 内重复调用回放上一次回执（Issue ）。

    local_only=True（本机重试）：强制使用原 task.runtime_id 同机重跑，
    跳过 pick_engine，不换机器。原 runtime_id 不可用（下线/不健康）→ 返回 4xx 错误，不切换。

    refresh_binding（Issue  / 6820）：默认 True = 按场景当前节点绑定重建 payload
    （错档快照默认自愈，回执 binding_source=refreshed）；显式 False = 原样重放（沿用原
    事件/任务载荷里的 skill/engine 绑定）。绑定读取失败时沿用原载荷并在回执/日志标注
    降级（binding_source=original_payload）。

    Issue ：入队失败一律显式 409/500（事件留可读失败原因），回执 task_id
    只为真实任务 id 或 null（附 note），不再用 "(new)" 占位冒充成功。
    Issue ：失败审计记 redispatch_failed + dispatch=failed（附 reason/
    candidate_base_url），成功仅在真正派发成功时记 dispatch=ok；失败日志单点 emit。
    """
    _guard_trace_target(seq)
    return _run_redispatch(
        seq, local_only=local_only, user=user, skip_debounce=False,
        clear_self_loop=bool(getattr(body, "clear_self_loop", False)),
        reason=str(getattr(body, "reason", "") or ""),
        refresh_binding=refresh_binding)


def redispatch_event_internal(seq: int, user: dict, refresh_binding: bool = True):
    try:
        return _run_redispatch(seq, local_only=False, user=user, skip_debounce=True,
                               refresh_binding=refresh_binding)
    except HTTPException as _he:
        if _he.status_code == 409:
            _record_redispatch_409(seq, _he.detail)
        raise


def _redispatch_audit_repo_key(seq: int) -> str:
    try:
        return (_load_event(seq) or {}).get("repo_key", "") or ""
    except Exception:
        return ""


def _redispatch_a2a_event(seq: int, evt: dict):
    import json as _json
    from src.domains.runtime import a2a_dispatch as _a2ad
    _target: dict = {}
    try:
        _payload = evt.get("payload") or evt.get("payload_raw") or "{}"
        if isinstance(_payload, str):
            _payload = _json.loads(_payload)
        _repo_key = evt.get("repo_key", "") or ""
        _bot_token = ""
        try:
            from src.domains.mgmt.public import get_repo_bot_token_no_global
            _bot_token = get_repo_bot_token_no_global(_repo_key) or ""
        except Exception:
            pass
        _target = _a2ad.resolve_a2a_dispatch_target(0)
        _a2a_base = (_target.get("base") or "").rstrip("/")
        _source = _target.get("source") or ""
        _candidates = [c.get("base_url") if isinstance(c, dict) else c
                       for c in (_target.get("candidates") or [])]
        _candidate_base = _target.get("candidate_base_url") or _a2a_base
        if not _a2a_base:
            raise _a2ad.A2AUnavailable(
                "A2A base_url unresolved",
                reason=_target.get("reason") or "A2A base_url unresolved",
                source=_source, candidates=_candidates)
        if not _target.get("verified"):
            raise _a2ad.A2AUnavailable(
                f"A2A 候选基址不可派发：{_a2a_base}",
                base_url=_candidate_base or _a2a_base, source=_source,
                reason=_target.get("reason") or "候选基址双重校验未通过",
                candidates=_candidates,
                hint="请显式指定可用的 A2A base_url（--base-url）后重试")
        _a2a_result = _a2ad.dispatch_a2a(
            _a2a_base,
            {"agent": evt.get("agent_type", ""), "payload": _payload},
            headers={"X-Bot-Token": _bot_token},
            timeout=30.0,
        )
        if _a2a_result.get("status") == "ok":
            _new_seq = _a2a_result.get("seq", 0)
            log.info(f"[redispatch] seq={seq} a2a re-dispatch ok, new seq={_new_seq}")
            _mark_event_redispatched(seq, _new_seq, "A2A")
            try:
                from src.domains.mgmt.public import set_meta_value as _smv
                import time as _tm
                _smv(f"redispatch:{seq}", str(_tm.time()))
            except Exception:
                pass
            from src.domains.runtime.event_store import mark_event_redispatch_of as _mark_redisp
            _mark_redisp(_new_seq, seq)
            return _redispatch_success(None, _new_seq, original_seq=seq,
                                       note="重派走 A2A 事件重建（新 seq 接管），无新 agent 任务")
        raise HTTPException(status_code=409, detail={"code": 409,
            "message": f"重派失败：A2A 重新交办未成功（{_a2a_result.get('status', 'unknown')}）"})
    except HTTPException:
        raise
    except _a2ad.A2ADispatchError as _de:
        _code = _a2ad.classify_dispatch_http_status(_de)
        _detail = _de.as_detail(_code)
        if not _detail.get("candidate_base_url"):
            _detail["candidate_base_url"] = (_target.get("candidate_base_url")
                                             or _de.base_url or "")
        if not _detail.get("source"):
            _detail["source"] = _target.get("source") or _de.source or ""
        if _code == 422:
            _detail.setdefault("hint", "重派通道不可用，请显式指定可用的 A2A "
                                       "base_url（--base-url）后重试")
        raise HTTPException(status_code=_code, detail=_detail) from _de
    except Exception as _e:
        _reason = f"重派派发异常（传输层）：{type(_e).__name__}: {str(_e)[:200]}"
        raise HTTPException(status_code=502, detail={
            "code": 502, "message": _reason[:300], "reason": _reason,
            "candidate_base_url": _target.get("candidate_base_url") or "",
            "source": _target.get("source") or "",
            "upstream_status": 0,
        }) from _e


def _enqueue_task_verified(seq: int, **enqueue_kwargs) -> str:
    from src.domains.runtime.engine.service import enqueue_task, is_task_claimable
    from src.domains.runtime.event_store import update_event_status

    def _fail(reason: str, code: int, error_code: str = ""):
        # 重派入队失败走统一 fail-closed 收口：非结构化失败记
        # failure_info.error_code=CREATE_TASK_FAILED 并计入失败指标；结构化参数/路由
        # 错误保留自身 error_code 并跳过创建任务失败指标。
        log.error(f"[redispatch] seq={seq} enqueue not effective: {reason}")
        try:
            from src.domains.runtime.pipeline.event_pipeline import (
                CREATE_TASK_FAILED_CODE, fail_event, record_create_task_failure,
            )
            _repo_key = ""
            try:
                _repo_key = str(enqueue_kwargs.get("repo_key") or "")
            except Exception:
                pass
            if not error_code:
                record_create_task_failure("enqueue_failed", _repo_key, seq, reason)
            fail_event(seq, reason, diag={
                "code": error_code or CREATE_TASK_FAILED_CODE, "phase": "dispatch",
                "module": "routes.events._enqueue_task_verified",
                "first_frame": "_enqueue_task_verified:_fail"})
        except Exception as ue:
            log.warning(f"[redispatch] seq={seq} failure-reason write failed: {ue}")
            try:
                update_event_status(seq, "failed", result=reason)
            except Exception as ue2:
                log.warning(f"[redispatch] seq={seq} fallback write failed: {ue2}")
        try:
            from src.domains.mgmt.public import set_meta_value
            set_meta_value(f"redispatch:error:{seq}", reason)
        except Exception as me:
            log.warning(f"[redispatch] seq={seq} failure-reason meta write failed: {me}")
        raise HTTPException(status_code=code, detail={"code": code, "message": reason})

    try:
        _new_task_id = enqueue_task(**enqueue_kwargs)
    except HTTPException:
        raise
    except ValueError as e:
        _fail(f"重派入队失败: {e}", 409, error_code=str(getattr(e, "error_code", "") or ""))
    except Exception as e:
        _fail(f"重派入队异常: {e}", 500, error_code=str(getattr(e, "error_code", "") or ""))
    if not _new_task_id:
        _fail("重派入队失败: enqueue_task 未返回任务 id（入队未生效）", 500)
    from src.kernel.session_manager import db_lock
    _row = None
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT status FROM agent_tasks WHERE id=?", (_new_task_id,))
            _row = c.fetchone()
    except Exception as e:
        _fail(f"重派后置校验异常: {e}", 500)
    _task_status = (_row[0] or "") if _row else ""
    if not _row or not is_task_claimable(_task_status):
        _fail(f"重派后置校验失败: 新任务 {_new_task_id} 未落库或状态不可认领"
              f"（status={_task_status or 'missing'}）", 500)
    return _new_task_id


def _build_enqueue_kwargs(old: dict, *, runtime_id: int, cwd: str, env_extra,
                          issue_session_id: str, plugin: bool,
                          pool_agent_type=None, pool_engine_ids: str = "",
                          pool_selector: str = "", pool_explicit=None,
                          event_type: str = "") -> dict:
    _pool_tag = (old.get("agent_type") or "") if plugin else ""
    _event_type = (event_type or old.get("event_type") or "").strip()
    _pool_exp = pool_explicit if pool_explicit is not None else old.get("pool_explicit")
    if _pool_exp is None:
        try:
            from src.domains.runtime.engine.engine_select import resolve_pool_explicit as _rpe_ev
            _pool_exp = _rpe_ev(pool_engine_ids, old.get("pool_engine_source") or "")
        except Exception as _rpe_exc:
            log.warning(f"resolve_pool_explicit fallback failed, defaulting "
                        f"pool_explicit=0 (broadcast semantics): {_rpe_exc}",
                        exc_info=True)
            _pool_exp = 0
    return dict(
        agent_session_id=old.get("agent_session_id") or "",
        runtime_id=runtime_id,
        event_seq=old.get("event_seq"),
        issue_id=old.get("issue_id") or "#0",
        repo_key=old.get("repo_key") or "",
        agent_type=old.get("agent_type") or "",
        skill=old.get("skill") or "",
        skill_id=old.get("skill_id") or 0,
        allow_user=bool(int(old.get("skill_allow_user")
                            if old.get("skill_allow_user") is not None else 0)),
        prompt=old.get("prompt") or "",
        cwd=cwd,
        runtime_session_id=old.get("runtime_session_id") or "",
        event_type=_event_type,
        account=old.get("account") or "",
        user_id=old.get("user_id") or 0,
        repo_gitcode_token=old.get("repo_gitcode_token") or "",
        env_extra=env_extra,
        server_url=old.get("server_url") or "",
        issue_session_id=issue_session_id,
        pool_tag=_pool_tag,
        pool_agent_type=_pool_tag if pool_agent_type is None else pool_agent_type,
        pool_engine_ids=pool_engine_ids,
        pool_selector=pool_selector,
        pool_engine_source=old.get("pool_engine_source") or "",
        pool_explicit=_pool_exp,
    )

def _redispatch_prompt_from_event(evt: dict, old: dict) -> tuple[str, str]:
    import json as _json

    payload = evt.get("payload") or {}
    if isinstance(payload, str):
        try:
            payload = _json.loads(payload)
        except Exception as _pe:
            return "", f"payload_parse_error:{type(_pe).__name__}"
    if not isinstance(payload, dict):
        payload = {}

    from src.kernel.a2a_context import _ctx_text as _a2a_ctx_text
    _ctx = _a2a_ctx_text(payload.get("context"))
    if not _ctx:
        _ctx = _a2a_ctx_text(payload.get("summary"))
    if not _ctx:
        _ctx = _a2a_ctx_text(evt.get("summary"))
    if not _ctx:
        _ctx = _a2a_ctx_text(evt.get("title"))
    if not _ctx:
        return "", "event_context_and_summary_empty"

    _repo_key = evt.get("repo_key") or old.get("repo_key") or ""
    try:
        from src.kernel.repo_key import from_repo_key as _frk
        _repository = _frk(_repo_key) or _repo_key
    except Exception:
        _repository = _repo_key
    _agent_type = old.get("agent_type") or evt.get("agent_type") or ""
    _skill = old.get("skill") or ""
    _issue_id = evt.get("issue_id") or old.get("issue_id") or ""
    _soul = str(evt.get("_soul") or "").strip()
    _soul_name = str(evt.get("_soul_name") or "").strip()
    if not _soul:
        _scene_id, _scene_uid = "", 0
        try:
            from src.api.session_store import get_issue_scene
            _scene_id, _scene_uid = get_issue_scene(_repo_key, _issue_id)
        except Exception:
            pass
        _soul, _scene_soul_name = _resolve_scene_soul_binding(
            _repo_key, _agent_type, _issue_id,
            scene_id=_scene_id, user_id=_scene_uid)
        if not _soul_name:
            _soul_name = _scene_soul_name
    _rebuilt_evt = {
        "type": evt.get("event_type") or "a2a_event",
        "repository": _repository,
        "source": evt.get("source") or "a2a",
        "issue_id": _issue_id,
        "repo_key": _repo_key,
        "_a2a_context": _ctx,
        "payload": payload,
    }
    if _soul:
        _rebuilt_evt["_soul"] = _soul
        _rebuilt_evt["_soul_name"] = _soul_name
    _skill_arg = _skill or ("" if _soul else _agent_type)
    try:
        from src.kernel.prompt_builder import build_devops_agent_prompt
        _prompt = build_devops_agent_prompt(
            _rebuilt_evt, [], "", [_skill_arg] if _skill_arg else [],
            runtime_id=old.get("runtime_id") or 0, agent_type=_agent_type,
            soul=_soul, soul_name=_soul_name)
    except Exception as _be:
        return "", f"prompt_build_error:{type(_be).__name__}"
    _prompt = (_prompt or "").strip()
    if not _prompt:
        return "", "prompt_build_empty"
    return _prompt, ""


def _resolve_redispatch_prompt(evt: dict, old: dict, history_lookup) -> tuple[dict, str, str]:
    _prompt = (old.get("prompt") or "").strip()
    if _prompt:
        return old, "snapshot", ""
    _rebuilt, _rebuild_miss = _redispatch_prompt_from_event(evt, old)
    if _rebuilt:
        _task = dict(old)
        _task["prompt"] = _rebuilt
        return _task, "event_payload", ""
    _miss = _rebuild_miss or "event_payload_unavailable"
    if history_lookup is not None:
        try:
            _good = history_lookup(evt.get("seq") or old.get("event_seq"))
        except Exception as _hle:
            _miss += f";history_query_error:{type(_hle).__name__}"
            log.warning(
                f"[redispatch] seq={evt.get('seq')} historical prompt lookup failed "
                f"(prior_task_id={old.get('id') or ''}, reason={type(_hle).__name__})")
        else:
            if _good and (_good.get("prompt") or "").strip():
                return _good, "snapshot", ""
            _miss += ";history_snapshot_empty"
    else:
        _miss += ";history_lookup_unavailable"
    return old, "none", _miss


def _resolve_scene_skill_binding(repo_key: str, agent_type: str, issue_id: str,
                                 scene_id: str = "", scene_uid: int = 0):
    if not scene_id:
        try:
            from src.api.session_store import get_issue_scene
            scene_id, scene_uid = get_issue_scene(repo_key, issue_id)
        except Exception as e:
            log.warning(f"[redispatch] refresh binding: scene lookup failed "
                        f"for {repo_key}#{issue_id}: {e}")
            return "", 0, "", 0
    if not scene_id:
        return "", 0, "", scene_uid
    try:
        from src.domains.runtime.pipeline.event_pipeline import (
            resolve_skill_from_pipeline, resolve_scene_node_skill_id)
        skill = resolve_skill_from_pipeline(
            repo_key, agent_type, scene_id=scene_id, user_id=scene_uid) or ""
        if not skill:
            return "", 0, scene_id, scene_uid
        node_sid = resolve_scene_node_skill_id(
            repo_key, agent_type, scene_id=scene_id, user_id=scene_uid) or 0
        skill_id = node_sid
        try:
            from src.domains.mgmt.public import resolve_skill_dispatch
            res = resolve_skill_dispatch(
                skill, node_sid, repo_key=repo_key, user_id=scene_uid,
                scene_id=scene_id, node_tag=agent_type, agent_type=agent_type,
                allow_user=False)
            if res.get("skill_name"):
                skill = res["skill_name"]
            if res.get("skill_id"):
                skill_id = int(res["skill_id"])
        except Exception as e:
            log.warning(f"[redispatch] refresh binding: skill dispatch resolve "
                        f"failed (degrade to original payload): {e}")
            return "", 0, scene_id, scene_uid
        return skill, skill_id, scene_id, scene_uid
    except Exception as e:
        log.warning(f"[redispatch] refresh binding: scene={scene_id} skill read "
                    f"failed: {e}")
        return "", 0, scene_id, scene_uid


def _resolve_scene_soul_binding(repo_key: str, agent_type: str, issue_id: str,
                                scene_id: str = "", user_id: int = 0):
    if not scene_id:
        try:
            from src.api.session_store import get_issue_scene
            scene_id, user_id = get_issue_scene(repo_key, issue_id)
        except Exception as e:
            log.warning(f"[redispatch] soul binding: scene lookup failed "
                        f"for {repo_key}#{issue_id}: {e}")
            return "", ""
    if not scene_id:
        return "", ""
    try:
        from src.domains.runtime.pipeline.event_pipeline import (
            resolve_soul_from_pipeline_pair)
        return resolve_soul_from_pipeline_pair(
            repo_key, agent_type, scene_id=scene_id, user_id=user_id)
    except Exception as e:
        log.warning(f"[redispatch] soul binding: scene={scene_id} soul read "
                    f"failed: {e}")
        return "", ""


def _rebuild_refreshed_prompt(evt: dict, old: dict, skill: str, skill_id: int,
                              soul: str = "", soul_name: str = "") -> str:
    import json as _json_rp
    try:
        from src.kernel.prompt_builder import build_devops_agent_prompt
        _evt = dict(evt)
        _payload = _evt.get("payload")
        if isinstance(_payload, str):
            try:
                _payload = _json_rp.loads(_payload) if _payload.strip() else {}
            except Exception:
                _payload = {}
        _evt["payload"] = _payload if isinstance(_payload, dict) else {}
        _evt["repo_key"] = old.get("repo_key") or _evt.get("repo_key") or ""
        _evt["issue_id"] = old.get("issue_id") or _evt.get("issue_id") or ""
        _evt["_skill_path"] = skill
        _evt["_skill_id"] = skill_id
        soul = str(soul or "").strip()
        soul_name = str(soul_name or "").strip()
        if soul:
            _evt["_soul"] = soul
            _evt["_soul_name"] = soul_name
        _skills_arg = ([skill] if skill
                       else ([] if soul else [old.get("agent_type") or ""]))
        return build_devops_agent_prompt(
            _evt, [], "", _skills_arg,
            skill_path=skill, runtime_id=int(old.get("runtime_id") or 0),
            agent_type=old.get("agent_type") or "", soul=soul, soul_name=soul_name) or ""
    except Exception as e:
        log.warning(f"[redispatch] refresh binding: prompt rebuild failed "
                    f"(keep original prompt): {e}")
        return ""


def _refresh_task_binding(old: dict, evt: dict, refresh_binding: bool):
    info = {
        "binding_source": "original_payload",
        "binding_degraded": False,
        "effective_skill": (old or {}).get("skill") or "",
        "effective_skill_id": int((old or {}).get("skill_id") or 0),
        "engine_source": "original_payload",
        "effective_engine": "",
    }
    if not refresh_binding:
        return old, info
    if not old:
        skill, skill_id, scene_id, _scene_uid = _resolve_scene_skill_binding(
            evt.get("repo_key") or "", evt.get("agent_type") or "",
            evt.get("issue_id") or "")
        if skill:
            info.update({"binding_source": "refreshed",
                         "effective_skill": skill,
                         "effective_skill_id": skill_id,
                         "binding_scene_id": scene_id,
                         "engine_source": "refreshed"})
        else:
            info["binding_degraded"] = True
            info["binding_reason"] = "scene current binding missing, fallback to original payload"
        return old, info
    repo_key = old.get("repo_key") or evt.get("repo_key") or ""
    agent_type = old.get("agent_type") or evt.get("agent_type") or ""
    issue_id = old.get("issue_id") or evt.get("issue_id") or ""
    skill, skill_id, scene_id, _scene_uid = _resolve_scene_skill_binding(
        repo_key, agent_type, issue_id)
    if not skill:
        info["binding_degraded"] = True
        info["binding_reason"] = "scene current binding missing, fallback to original payload"
        log.warning(f"[redispatch] seq={evt.get('seq')} refresh_binding requested but "
                    f"scene={scene_id or '-'} node={agent_type or '-'} has no skill binding; "
                    f"fallback to original payload skill={old.get('skill') or '-'}")
        return old, info
    updated = dict(old)
    updated["skill"] = skill
    updated["skill_id"] = skill_id
    updated["skill_allow_user"] = 0
    _soul, _soul_name = _resolve_scene_soul_binding(repo_key, agent_type, issue_id,
                                                    scene_id=scene_id,
                                                    user_id=_scene_uid)
    _prompt = _rebuild_refreshed_prompt(evt, old, skill, skill_id,
                                        soul=_soul, soul_name=_soul_name)
    if _prompt:
        updated["prompt"] = _prompt
    info.update({
        "binding_source": "refreshed",
        "effective_skill": skill,
        "effective_skill_id": skill_id,
        "binding_scene_id": scene_id,
        "engine_source": "refreshed",
    })
    log.info(f"[redispatch] seq={evt.get('seq')} refresh_binding: binding refreshed "
             f"(skill={skill or '-'} skill_id={skill_id} scene={scene_id or '-'})")
    return updated, info


def _redispatch_binding_extra(info: dict, engine_id=None) -> dict:
    extra = dict(info or {})
    if engine_id:
        extra["effective_engine"] = engine_id
    return extra


def _apply_refreshed_binding_to_row(cursor, task_id: str, old: dict, info: dict) -> None:
    if not task_id or not old or (info or {}).get("binding_source") != "refreshed":
        return
    cursor.execute(
        "UPDATE agent_tasks SET skill=?, skill_id=?, skill_allow_user=?, prompt=? WHERE id=?",
        (old.get("skill") or "", int(old.get("skill_id") or 0),
         int(old.get("skill_allow_user") or 0), old.get("prompt") or "", task_id))


def _redispatch_private_repo_loop_guard_runtime(runtime_id, repo_key, *,
                                                issue_id="", agent_type="",
                                                user_id=0, seq=0,
                                                pool_engine_ids="",
                                                pool_selector="",
                                                context=""):
    from src.domains.runtime.engine.repo_dispatch_policy import (
        private_repo_loop_runtime_guard)
    _rid, _reason = private_repo_loop_runtime_guard(
        runtime_id, repo_key, issue_id=issue_id, agent_type=agent_type,
        user_id=user_id, pool_engine_ids=pool_engine_ids,
        pool_selector=pool_selector, log_fn=log.warning,
        context=context or f"[redispatch] seq={seq}")
    return _rid, _reason


def _redispatch_private_repo_loop_guard_pool(engine_ids, repo_key, *,
                                             issue_id="", agent_type="",
                                             user_id=0, seq=0, cursor=None,
                                             context=""):
    from src.domains.runtime.engine.repo_dispatch_policy import (
        private_repo_loop_pool_guard)
    _allowed, _reason, _dropped = private_repo_loop_pool_guard(
        engine_ids, repo_key, issue_id=issue_id, agent_type=agent_type,
        user_id=user_id, cursor=cursor, log_fn=log.warning,
        context=context or f"[redispatch] seq={seq}")
    return _allowed, _reason


def _redispatch_event(*, seq: int, local_only: bool = False, user: dict,
                      skip_debounce: bool = False, clear_self_loop: bool = False,
                      reason: str = "", refresh_binding: bool = True):
    """重派实现（公共路由 redispatch_event 与内部通道 redispatch_event_internal 共用）。

    skip_debounce=True 只允许服务内调用传入（takeover abort 的原子重派）；HTTP 路径恒为 False。
    refresh_binding=True 时按场景当前 skill/engine 绑定重建任务载荷（Issue ）。
    """
    import json as _json
    from src.kernel.session_manager import db_lock
    db = _rt_db
    from src.domains.runtime.engine.service import requeue_task, get_task, enqueue_task, update_task_status

    # 1) 幂等：30s 内已重派过则拒绝
    try:
        from src.domains.mgmt.public import get_meta_value, set_meta_value
        _last = get_meta_value(f"redispatch:{seq}") or ""
        if _last:
            import time as _time
            try:
                if _time.time() - float(_last) < 30 and not skip_debounce:
                    raise HTTPException(status_code=409, detail={"code": 409, "message": "已重新派发过，请 30s 后再试"})
            except ValueError:
                pass
    except HTTPException:
        raise
    except Exception:
        pass

    evt = _load_event(seq)

    # 事件行 event_type 是复派发快照的真值；旧任务行在历史 a2a 复派发中可能为空，
    # 不可用空串覆盖事件行，否则 DEVOPS_EVENT_TYPE 随本机直连/快照重建丢失。
    from src.domains.runtime.pipeline.event_pipeline import event_type_from_evt as _event_type_from_evt
    _evt_row_type = _event_type_from_evt(evt)

    from src.api.deps import check_repo_access
    check_repo_access(user, evt.get("repo_key", "") or "")

    # 已折叠终结的 Issue 拒绝重派/重放（覆盖人工补发路径）。守卫放在
    # 鉴权之后——未授权请求不得先拿到 409 与承载 PR 信息，也不得先写 skip 审计。
    try:
        from src.domains.runtime.pr_issue_auto_close import (
            check_fold_terminal, fold_terminal_skip_result)
        from src.kernel.issue_ident import native_issue_number
        _fold_num = native_issue_number(evt.get("issue_id"))
        if _fold_num:
            _fold = check_fold_terminal(evt.get("repo_key", "") or "", _fold_num,
                                        evt.get("agent_type", "") or "",
                                        detail_prefix=f"redispatch seq={seq}")
            if _fold:
                _fold_detail = fold_terminal_skip_result(
                    _fold, evt.get("agent_type", "") or "", seq=seq, status="rejected")
                _fold_detail.update({
                    "code": 409,
                    "message": "该 Issue 已折叠终结（承载 PR 已合入），拒绝重派",
                })
                raise HTTPException(status_code=409, detail=_fold_detail)
    except HTTPException:
        raise
    except Exception as _fold_e:  # noqa: BLE001 - 守卫失败按未命中放行
        log.warning(f"[redispatch] folded-terminal check failed: {_fold_e}")

    # 无关联任务的路径也带默认绑定信息（有任务时下面按快照刷新）。
    _, _binding_info = _refresh_task_binding(None, evt, refresh_binding)

    # 旧版入口审计留痕已移至出口包装（成功 redispatch/失败 redispatch_failed
    # 复用与快照重建、终态重建、无关联任务重触发等分支全部收敛到这一处，避免只在
    # 某个分支加判定而漏掉其余出口（重派会与本地接管会话双写同一 worktree）。

    _tko_repo_key = evt.get("repo_key", "") or ""
    _tko_issue_raw = evt.get("issue_id", "") or ""
    if _tko_repo_key and _tko_issue_raw:
        _tko_issue_id = ""
        _tko_sess = None
        try:
            from src.domains.runtime.engine.takeover import active_takeover_for
            from src.domains.runtime.pipeline.event_pipeline import _takeover_issue_id
            _tko_issue_id = _takeover_issue_id(_tko_issue_raw)
            _tko_sess = active_takeover_for(_tko_repo_key, _tko_issue_id) if _tko_issue_id else None
        except Exception as _tko_e:
            log.warning(f"[redispatch] takeover guard check failed (allow): {_tko_e}")
        if _tko_sess:
            log.info(f"[redispatch] seq={seq} blocked: {_tko_repo_key}{_tko_issue_id} "
                     f"under active takeover {_tko_sess.get('id')} "
                     f"(agent={_tko_sess.get('agent_type')})")
            raise HTTPException(status_code=409, detail={
                "code": 409,
                "message": "接管进行中，已拦截重派（already_taken_over）",
                "takeover_id": _tko_sess.get("id") or "",
            })

    # 1.0a）自循环回声禁止经重派复活。
    # 判定按本条事件现算，与首派同源：操作者命中 bot 名单（路径 A）或 user-token 仓里
    # 操作者与主机账号同源且有在跑任务（路径 B）→ 拦；此外内容命中代发台账 → 拦
    # （该内容是我们代发的，与操作者无关）。留痕只在判据此刻不可用时兜底，不因同一
    # Issue 的历史留痕封禁同类型的正常事件。
    #
    # 拦截命中时提供 owner/维护者的受控清除分支
    # （clear_self_loop=True + 必填 reason + 仓库 owner/维护者强校验）。被拦事件无 agent_task，

    # 重派只能走 no-task 的 run_pipeline(replay=True)，故向本次重放传一次性放行坐标打破
    # 「清除等重派成功 / 重派等清除标记」死锁（详见 _self_loop_replay_bypass）；重派成功后
    # 再由 _run_redispatch 调 _finalize_self_loop_clear 清除标记并写审计（失败路径不删标记，
    # 无需补偿，避免「已清除未重派」半完成态）。
    # 未携带清除意图的调用仍 409 拒绝，并在错误体携带自助入口标识。
    _blk = _self_loop_block_info(evt)
    # 仅在「确实被拦截 + owner/维护者校验通过 + 原因非空」时才授予一次性放行；
    # 未拦截事件即使携带 clear_self_loop 也不放行（否则普通仓库成员可借清除参数
    # 绕过重放期间的 self-loop/marker 护栏）。
    _clear_authorized = False
    if _blk.get("blocked"):
        _self_service = _self_service_detail(seq, evt, user, _blk)
        if clear_self_loop:
            if not _self_service.get("allowed"):
                raise HTTPException(status_code=403, detail={
                    "code": 403, "error_code": "repo_role_required",
                    "message": "仅该事件所属仓库的 owner/维护者可清除自循环标记并重派",
                    "self_service": _self_service,
                })
            if not (reason or "").strip():
                raise HTTPException(status_code=400, detail={
                    "code": 400, "error_code": "reason_required",
                    "message": "清除自循环标记前必须填写原因",
                    "self_service": _self_service,
                })
            _clear_authorized = True
        else:
            _msg = (("事件操作者为平台账号（" + (_blk.get("reason") or "") + "），重派会复活自循环"
                     "；仓库 owner/维护者可填原因受控清除后重派")
                    if _blk.get("source") == "actor" else
                    "事件曾被自循环检测拦截（" + (_blk.get("reason") or "") + "），重派需管理台人工处置"
                    if _blk.get("source") == "event_skipped" else
                    "事件内容为系统代发（台账命中），重派会复活自循环，已拒绝")
            raise HTTPException(status_code=409, detail={
                "code": 409, "message": _msg, "self_service": _self_service,
            })

    # 1.0b）：评论族事件重派的派发幂等守卫——(repo, agent, comment_id)
    # 命中且 event_seq 不同（跨 seq 重放）→ 拒绝重派并回显命中事件 seq（该评论
    # 已有首派事件，重复重派会再次送达同一 Agent 产生重复回执）；同 seq（本事件
    # 自身恢复）放行。无 cid / 非评论事件不拦截。
    try:
        _evt_type_4088 = evt.get("event_type", "") or ""
        from src.domains.runtime.pipeline.event_pipeline import (
            _COMMENT_EVENT_TYPES as _comment_evt_types_4088,
        )
        if _evt_type_4088 in _comment_evt_types_4088:
            _pl_4088 = evt.get("payload") or {}
            if isinstance(_pl_4088, str):
                try:
                    import json as _pj4088
                    _pl_4088 = _pj4088.loads(_pl_4088)
                except Exception:
                    _pl_4088 = {}
            if isinstance(_pl_4088, dict):
                from src.kernel.repo_key import parse_repo_key as _prk4088
                from src.kernel.outbound_ledger import extract_event_content_id as _xid4088
                from src.domains.runtime.event_store import comment_dispatch_guard_allows_redispatch
                _prov4088 = _prk4088(evt.get("repo_key", "") or "")[0]
                _cid4088 = _xid4088(_prov4088, _pl_4088)
                if _cid4088:
                    _gate4088 = comment_dispatch_guard_allows_redispatch(
                        evt.get("repo_key", "") or "",
                        evt.get("agent_type", "") or "", _cid4088, seq)
                    if not _gate4088.get("allowed"):
                        _hit4088 = int(_gate4088.get("hit_seq") or 0)
                        log.info(f"[redispatch] seq={seq} blocked: comment_id={_cid4088} "
                                 f"already dispatched at seq={_hit4088} (duplicate_comment_dispatch)")
                        raise HTTPException(status_code=409, detail={"code": 409,
                            "message": f"重复评论派发：comment_id={_cid4088} 已有派发事件 "
                                       f"seq={_hit4088}，请改为重派该事件",
                            "idempotent": True, "idempotent_hit_seq": _hit4088})
    except HTTPException:
        raise
    except Exception as _e4088:
        log.warning(f"[redispatch] comment dispatch guard check failed (allow-through): {_e4088}")

    # 1.5）onboarding 主事件重派 → 任务级自愈（重构后兼容）：
    #     历史 onboarding_exp/onboarding_explore 事件仍可能被 redispatch；onboarding 后端已改为「按模板创建标准任务」，
    #     旧事件映射到新任务 type（onboarding_exp→experience，onboarding_explore→dev）后走 retry_onboarding_task 补建。
    _onb_target = (
        "experience" if evt.get("event_type") == "onboarding_exp"
        else "dev" if evt.get("event_type") == "onboarding_explore" else ""
    )
    if _onb_target:
        from src.kernel.repo_key import split_owner_repo
        from src.domains.runtime.onboarding import retry_onboarding_task
        _owner, _repo = split_owner_repo(evt.get("repo_key", "") or "")
        log.info(f"[redispatch] seq={seq} onboarding {_onb_target}: task-level retry, repo={evt.get('repo_key')}")
        _res = retry_onboarding_task(evt.get("repo_key", "") or "", _owner, _onb_target)
        try:
            _mark_event_redispatched(seq, None, "onboarding 重建任务")
        except Exception:
            pass
        try:
            from src.domains.mgmt.public import set_meta_value as _smv
            import time as _time
            _smv(f"redispatch:{seq}", str(_time.time()))
        except Exception:
            pass
        if not (_res or {}).get("ok"):
            raise HTTPException(status_code=409, detail={"code": 409,
                "message": f"引导重派失败：{(_res or {}).get('reason', 'unknown')}"})
        # 引导重派为任务级自愈（无新 agent 任务）——回执 task_id=None
        # + note 说明，不再用 "(new)" 占位冒充任务 id。
        return _redispatch_success(None, (_res or {}).get("seq", 0), original_seq=seq,
                                   note="onboarding 重派走任务级自愈重建，不产生新 agent 任务（task_id 为空）",
                                   **_redispatch_binding_extra(_binding_info))

    task_id = ""
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, status, runtime_id FROM agent_tasks WHERE event_seq=? ORDER BY created_at DESC LIMIT 1", (seq,))
        tr = c.fetchone()
        if tr:
            task_id, task_status, _orig_rid = tr[0], tr[1] or "", tr[2] or 0
    # 回执 task_id 一律返回收敛后实际有效任务（queued 复用=原 ID，终态重建=新 ID）
    _effective_task_id = task_id
    _effective_engine_id = _orig_rid if tr else 0
    # （QA 第二轮）：终态重建时保存被取代的旧任务快照，供 retry_preview
    # 保留历史 attempt/幂等键（见 _redispatch_success.prior_task）。
    _prior_task = None

    # 上一轮 engine 会话未终态（活跃会话登记命中，或任务行处于执行中
    # 且带非空会话指针）→ 拒绝重派，避免旧会话未收敛时拉起第二个会话覆盖同一工区。
    if task_id:
        try:
            from src.domains.runtime.engine import engine_session as _es_rd
            if _es_rd.has_active_session(task_id):
                _active_rows = _es_rd.list_active_sessions(task_id)
                _active_id = (_active_rows[0].get("id") if _active_rows else "") or ""
                log.info(f"[redispatch] seq={seq} blocked: task {task_id} has active "
                         f"engine session {_active_id or '-'}")
                raise HTTPException(status_code=409, detail={
                    "code": 409,
                    "error_code": "previous_engine_session_active",
                    "message": "上一轮引擎会话尚未进入终态，已拒绝重派；请先终止或等待该会话结束后再重试",
                    "active_session_id": _active_id,
                })
        except HTTPException:
            raise
        except Exception as _es_rd_e:
            log.warning(f"[redispatch] seq={seq} engine session guard check failed "
                        f"(allow): {_es_rd_e}")

    # 2.5) local_only：本机重试分支 — 强制使用原 runtime_id，跳过 pick_engine，不换机器
    if local_only:
        if not task_id:
            raise HTTPException(status_code=409, detail={"code": 409,
                "message": "无关联任务，无法本机重试"})
        old = get_task(task_id)
        if not old:
            raise HTTPException(status_code=404, detail={"code": 404,
                "message": "关联任务不存在，无法本机重试"})
        old, _binding_info = _refresh_task_binding(old, evt, refresh_binding)
        # 旧任务行 event_type 可能为空（历史 a2a 复派发），按事件行补真值。
        _evt_type = _evt_row_type or old.get("event_type") or ""
        _orig_rid = old.get("runtime_id") or 0
        if not _orig_rid:
            raise HTTPException(status_code=409, detail={"code": 409,
                "message": "原任务未绑定引擎（runtime_id=0），无法本机重试"})
        from src.domains.runtime.engine.service import runtime_credential_id, _remote_runtime_ready
        try:
            with db_lock:
                c = db.cursor()
                c.execute("SELECT status, healthy FROM agent_runtimes WHERE id=?", (_orig_rid,))
                _rh = c.fetchone()
        except Exception:
            _rh = None
        if not _rh or (_rh[0] or "") != "online" or not _rh[1]:
            raise HTTPException(status_code=409, detail={"code": 409,
                "message": "原执行机器不可用（引擎下线或不健康），无法本机重试"})
        # 远端引擎额外心跳校验
        _cid = runtime_credential_id(_orig_rid) or 0
        if _cid > 0 and not _remote_runtime_ready(_orig_rid):
            raise HTTPException(status_code=409, detail={"code": 409,
                "message": "原执行机器不可用（远端引擎失联），无法本机重试"})

        _guard_rid, _guard_reason = _redispatch_private_repo_loop_guard_runtime(
            _orig_rid, old.get("repo_key") or "",
            issue_id=old.get("issue_id") or "",
            agent_type=old.get("agent_type") or "",
            user_id=old.get("user_id") or 0, seq=seq,
            pool_engine_ids=old.get("pool_engine_ids") or "",
            pool_selector=old.get("pool_selector") or "",
            context=f"[redispatch] seq={seq} local_only")
        if _guard_reason:
            raise HTTPException(status_code=409, detail={"code": 409,
                "error_code": _guard_reason,
                "message": f"私有仓重派授权失败（{_guard_reason}），已拒绝本机重试"})

        # 旧任务仍为 queued → 同事务原子复用原任务行（同机重派不新建副本，
        # 避免"旧 queued 行 + 新 queued 行"双可领取副本）。UPDATE 带 status='queued' 守卫，
        # 窗口期被领取（rowcount=0）则落到下方快照重建分支按新状态处理，不留半状态。
        if (old.get("status") or "") == "queued":
            with db_lock:
                clq = db.cursor()
                clq.execute(
                    "UPDATE agent_tasks SET runtime_id=?, started_at=NULL, completed_at=NULL, exit_code=NULL "
                    "WHERE id=? AND status='queued'",
                    (_orig_rid, task_id))
                _lq_reused = clq.rowcount > 0
                if _lq_reused:
                    _apply_refreshed_binding_to_row(clq, task_id, old, _binding_info)
                db.commit()
            if _lq_reused:
                if _cid == 0:
                    try:
                        from src.domains.runtime.engine.direct_executor import _execute_agent, start_direct_agent
                        from src.domains.runtime.engine.engine_select import engine_name as _en
                        from src.kernel.repo_key import from_repo_key as _frk
                        _be = _en(_orig_rid) or ""
                        _rk = old.get("repo_key") or ""
                        _evt_lq = {
                            "repo_key": _rk,
                            "repository": _frk(_rk),
                            "source": (_rk.split(":", 1)[0] if ":" in _rk else "gitcode"),
                            "issue_id": old.get("issue_id") or "",
                            "agent_type": old.get("agent_type") or "",
                            "event_type": _evt_type,
                            "type": _evt_type,
                            "payload": {},
                        }
                        start_direct_agent(_execute_agent, (
                            _rk, seq, old.get("agent_type") or "", _be, old.get("skill") or "",
                            _evt_lq, _orig_rid, task_id,
                        ), name=f"redispatch-{seq}")
                        log.info(f"[redispatch] seq={seq} local_only: queued reuse direct started on rid={_orig_rid}")
                    except Exception as e:
                        log.warning(f"[redispatch] seq={seq} local_only: queued reuse direct failed: {e}")
                from src.domains.runtime.event_store import reset_event_terminal
                reset_event_terminal(seq)
                from src.domains.runtime.engine.service import reissue_task_session_token
                _tok_reissue = reissue_task_session_token(task_id, clear_on_failure=False)
                try:
                    from src.domains.mgmt.public import set_meta_value
                    import time as _time
                    set_meta_value(f"redispatch:{seq}", str(_time.time()))
                except Exception:
                    pass
                log.info(f"[redispatch] seq={seq} local_only: queued task {task_id} reused on rid={_orig_rid} by={user.get('username','')}")
                _mark_reissue_success(seq)
                return _redispatch_success(task_id, seq, local_only=True,
                                           token_reissued=bool(_tok_reissue.get("token")),
                                           token_snapshot=_tok_reissue.get("snapshot"),
                                           **_redispatch_binding_extra(_binding_info, _orig_rid))


        # 校验通过 → 复用原 task 快照参数 + 原 runtime_id 新建任务（不调 pick_engine）
        from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode as _is_plugin_mode
        _sid = old.get("issue_session_id") or ""
        try:
            from src.domains.runtime.pipeline.event_pipeline import get_agent_workdir
            _cwd = get_agent_workdir(old.get("repo_key") or "", old.get("agent_type") or "",
                                    old.get("issue_id") or "", _task_pr_number(old))
        except Exception:
            _cwd = old.get("cwd") or ""
        _is_local_direct = (_cid == 0)
        # 重派丢 env 修复（2026-10-10 事故）：复用正常入队的 env 组装，不再传空 env_extra
        # PR 订阅事件的 scene_id 列即订阅场景，作为 override 传入防止
        # 重派 env 被重新解析回 Issue 场景；普通事件 scene_id 与 issue_id 解析同值
        from src.domains.runtime.pipeline.event_pipeline import build_task_env as _bte
        # 旧任务行 event_type 可能为空（历史 a2a 复派发），按事件行补真值。
        _rebuild_env = _bte(repo_key=old.get("repo_key") or "",
                            agent_type=old.get("agent_type") or "",
                            issue_id=old.get("issue_id") or "",
                            runtime_id=_orig_rid,
                            account=old.get("account") or "",
                            issue_number=old.get("issue_id") or "",
                            scene_id_override=_redispatch_scene_override(evt),
                            event_type=_evt_type, evt=evt)
        # [ 补漏 2026-11-18] 本分支是 local_only「本机重试」，语义就是钉住原引擎、
        # 不换机器，因此池列仍取旧任务快照（按场景改写圈池会与钉住的 runtime_id 打架：
        # 场景切 selector 后原引擎不在标签命中集，bound claim 会被 selector 守卫 fail-closed）。
        # 双池互斥由 enqueue_task 单点收口兜底（见 service.enqueue_task）。
        _pool_ids_l = old.get("pool_engine_ids") or ""
        _pool_sel_l = old.get("pool_selector") or ""
        # 失败不吞——同机重试入队三段式收口（异常/未入队显式 409/500，
        # 成功回执真实 task_id；字段组装收敛 _build_enqueue_kwargs 单一来源）
        _new_task_id = _enqueue_task_verified(
            seq, **_build_enqueue_kwargs(
                old, runtime_id=_orig_rid, cwd=_cwd, env_extra=_rebuild_env,
                issue_session_id=_sid, plugin=_is_plugin_mode(),
                pool_agent_type="", pool_engine_ids=_pool_ids_l,
                pool_selector=_pool_sel_l, event_type=_evt_type))
        if _is_local_direct and _new_task_id:
            try:
                from src.domains.runtime.engine.direct_executor import _execute_agent, start_direct_agent
                from src.domains.runtime.engine.engine_select import engine_name as _en
                from src.kernel.repo_key import from_repo_key as _frk
                _be = _en(_orig_rid) or ""
                _skill_name = old.get("skill") or ""
                _rk = old.get("repo_key") or ""
                _evt = {
                    "repo_key": _rk,
                    "repository": _frk(_rk),
                    "source": (_rk.split(":", 1)[0] if ":" in _rk else "gitcode"),
                    "issue_id": old.get("issue_id") or "",
                    "agent_type": old.get("agent_type") or "",
                    "event_type": _evt_type,
                    "type": _evt_type,
                    "payload": {},
                }
                start_direct_agent(_execute_agent, (
                    old.get("repo_key") or "", seq, old.get("agent_type") or "",
                    _be, _skill_name, _evt, _orig_rid, _new_task_id,
                ), name=f"redispatch-{seq}")
                log.info(f"[redispatch] seq={seq} local_only: direct execution started on rid={_orig_rid}")
            except Exception as e:
                log.warning(f"[redispatch] seq={seq} local_only: direct execution failed: {e}")
        # 事件状态回写 running（redispatch 语义：重置终态，允许重跑成功后 complete 覆盖）
        from src.domains.runtime.event_store import reset_event_terminal
        reset_event_terminal(seq)
        from src.domains.runtime.engine.service import reissue_task_session_token
        _tok_reissue = reissue_task_session_token(_new_task_id, clear_on_failure=False)
        try:
            from src.domains.mgmt.public import set_meta_value
            import time as _time
            set_meta_value(f"redispatch:{seq}", str(_time.time()))
        except Exception:
            pass
        log.info(f"[redispatch] seq={seq} local_only: same-machine retry on rid={_orig_rid} task={_new_task_id} by={user.get('username','')}")
        _mark_reissue_success(seq)
        return _redispatch_success(_new_task_id, seq, local_only=True,
                                   prior_task=old,
                                   token_reissued=bool(_tok_reissue.get("token")),
                                   token_snapshot=_tok_reissue.get("snapshot"),
                                   **_redispatch_binding_extra(_binding_info, _orig_rid))

    if task_id and task_status in ("dispatched", "running"):
        try:
            from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
            _is_plugin = is_plugin_mode()
        except Exception:
            _is_plugin = False

        if _is_plugin:
            _new_rid = 0
            # 开关开启时不识别本机直连引擎——本分支不做本机回退、不触发直跑。
            _hide_local_engine = _local_engine_switch_on()
            # 短锁只读任务快照；隐私判定/专属池解析是网络与重查询，统一放在 db_lock 外。
            with db_lock:
                c0 = db.cursor()
                c0.execute("SELECT pool_tag, pool_engine_ids, pool_selector, repo_key, user_id FROM agent_tasks WHERE id=?", (task_id,))
                _ptag_row = c0.fetchone()
            import json as _json_pe
            _ptag = ""
            _pool_eids = []
            _psel = ""
            _task_repo = ""
            _task_uid = 0
            if _ptag_row:
                _ptag = _ptag_row[0] or ""
                try:
                    _raw_eids = _ptag_row[1] or ""
                    if _raw_eids:
                        _pool_eids = [int(x) for x in _json_pe.loads(_raw_eids) if x]
                except Exception:
                    pass
                _psel = _ptag_row[2] or ""
                _task_repo = _ptag_row[3] or ""
                _task_uid = _ptag_row[4] or 0
            _task_private = False
            _priv_pool_empty = False
            _guard_reason = ""
            if _task_repo:
                try:
                    from src.domains.runtime.engine.repo_dispatch_policy import repo_is_private as _rip
                    _task_private = bool(_rip(_task_repo))
                except Exception as _e_priv:
                    log.warning(f"redispatch: repo_is_private failed for {_task_repo}, fail-closed: {_e_priv}")
                    _task_private = True
            if _task_private and not _psel:
                _guarded_eids = []
                _pool_was_empty = not _pool_eids
                if _pool_eids:
                    _guarded_eids, _guard_reason = _redispatch_private_repo_loop_guard_pool(
                        _pool_eids, _task_repo,
                        issue_id=evt.get("issue_id") or "",
                        agent_type=evt.get("agent_type") or "",
                        user_id=_task_uid, seq=seq,
                        context=f"[redispatch] seq={seq} plugin")
                else:
                    from src.domains.runtime.engine.repo_dispatch_policy import private_repo_loop_scene
                    from src.domains.runtime.engine.engine_select import private_repo_scene_pool_ids
                    _lscene, _lscene_uid, _lscene_err = private_repo_loop_scene(
                        _task_repo, issue_id=evt.get("issue_id") or "")
                    if _lscene_err:
                        _guard_reason = _lscene_err
                    else:
                        _guarded_eids, _guard_reason, _ = private_repo_scene_pool_ids(
                            _lscene, evt.get("agent_type") or "", _task_repo,
                            user_id=_task_uid or _lscene_uid,
                            issue_creator=evt.get("actor") or "")
                if not _guarded_eids:
                    _guard_reason = _guard_reason or "private_repo_unbound_engine"
                    if _pool_was_empty:
                        raise HTTPException(status_code=409, detail={
                            "code": 409,
                            "message": (f"私有仓库 {_task_repo} 重派需 Loop 指定专属 workagent："
                                        f"未解析到可用专属池（reason_code={_guard_reason}）"),
                            "error_code": _guard_reason,
                            "reason_code": _guard_reason,
                        })
                    _priv_pool_empty = True
                    log.warning(
                        f"[redispatch] seq={seq} plugin: private repo {_task_repo} "
                        f"no authorized Loop pool, skip public reassignment "
                        f"(reason_code={_guard_reason})")
                _pool_eids = _guarded_eids
            with db_lock:
                c2 = db.cursor()
                # Requeue
                # 手工重派回队同样刷新 900s 硬窗口计时基线（与回收/回炉
                # 各路径一致，防旧 created_at 在下一轮 sweep 立即误判死）。
                from src.domains.runtime.engine.service import _queued_baseline_set_fragment
                _qbs_sql, _qbs_param = _queued_baseline_set_fragment()
                c2.execute("UPDATE agent_tasks SET status='queued', started_at=NULL"
                           + _qbs_sql + " WHERE id=? AND status IN ('dispatched','running')",
                           _qbs_param + (task_id,))
                _requeued = c2.rowcount > 0
                if _requeued:
                    if refresh_binding:
                        _rq_old, _binding_info = _refresh_task_binding(
                            get_task(task_id), evt, refresh_binding)
                        _apply_refreshed_binding_to_row(c2, task_id, _rq_old, _binding_info)
                    c2.execute("SELECT runtime_id FROM agent_tasks WHERE id=?", (task_id,))
                    _old_rid_row = c2.fetchone()
                    if _old_rid_row and _old_rid_row[0]:
                        from src.domains.runtime.engine.service import release_busy_slot
                        release_busy_slot(_old_rid_row[0], cursor=c2)
                    # Reassign to an online engine with the right tag + scope isolation
                    # Prefer remote (credential_id > 0) so workers can claim; fall back to local direct
                    # pool_engine_ids 非空 → 限定场景绑定的引擎列表（与首次派发一致）
                    # pool_engine_ids 为空 → 加 scope 过滤（与 claim_by_tag 对齐）
                    # [ selector 重派修复 2026-11-11 ②贴证旁路] selector 任务跳过
                    # tag+scope 贴证（该 SQL 无 selector 圈池，会旁路 claim 侧 selector 守卫）；
                    # 置 runtime_id=0 → claim_by_tag 的 _selector_guard_blocks 圈池认领。
                    if _psel:
                        c2.execute("UPDATE agent_tasks SET runtime_id=0 WHERE id=?", (task_id,))
                        log.info(f"[redispatch] seq={seq} plugin: selector task {task_id} "
                                 f"kept queued for claim guard (pool_selector present)")
                    elif _ptag:
                        if _priv_pool_empty:
                            c2.execute("UPDATE agent_tasks SET runtime_id=0 WHERE id=?", (task_id,))
                            log.info(f"[redispatch] seq={seq} plugin: private repo task {task_id} kept queued runtime_id=0 (no authorized Loop pool)")
                        elif _pool_eids:
                            _ph = ",".join("?" * len(_pool_eids))
                            _scope_extra = f" AND ar.id IN ({_ph})"
                            _scope_params = list(_pool_eids)
                            _select_engine = True
                        else:
                            _repo_bare = _task_repo.split(":", 1)[1] if ":" in _task_repo else _task_repo
                            _scope_extra, _scope_params = _engine_scope_extra(_repo_bare, _task_uid)
                            _select_engine = True
                        if not _priv_pool_empty:
                            from src.domains.runtime.pipeline.redispatch_flow import (
                                _redispatch_select_engine_row as _select_row,
                                _redispatch_record_selection as _record_sel)
                            _sel_state = type('S', (), {
                                '_binding_info': _binding_info})()
                            _new_rid_row, _sel_info = _select_row(
                                c2, _ptag, _scope_extra, _scope_params,
                                require_remote=True,
                                allow_local_fallback=not _hide_local_engine and not _task_private)
                            _record_sel(_sel_state, _sel_info)
                            if _new_rid_row:
                                _new_rid = _new_rid_row[0]
                                c2.execute("UPDATE agent_tasks SET runtime_id=? WHERE id=?", (_new_rid, task_id))
                                log.info(f"[redispatch] seq={seq} plugin: reassigned task {task_id} to rid={_new_rid} (tag={_ptag})")
                            else:
                                c2.execute("UPDATE agent_tasks SET runtime_id=0 WHERE id=?", (task_id,))
                                if _hide_local_engine:
                                    log.warning(
                                        f"[redispatch] seq={seq} plugin: no remote engine with tag={_ptag} "
                                        f"(engine_unavailable); local engine recognition disabled by "
                                        f"disable_recognize_local_engine, runtime_id=0")
                                else:
                                    log.warning(f"[redispatch] seq={seq} plugin: no engine with tag={_ptag}, cleared runtime_id")
                db.commit()
                _effective_engine_id = _new_rid or _effective_engine_id

            if _new_rid and not _hide_local_engine:
                try:
                    from src.domains.runtime.engine.service import runtime_credential_id
                    _cid = runtime_credential_id(_new_rid) or 0
                    if _cid == 0:
                        from src.domains.runtime.engine.direct_executor import _execute_agent, start_direct_agent
                        from src.domains.runtime.engine.engine_select import engine_name
                        from src.kernel.repo_key import from_repo_key as _frk2
                        _be = engine_name(_new_rid) or ""
                        _evt = {
                            "repo_key": evt.get("repo_key", ""),
                            "repository": _frk2(evt.get("repo_key", "")),
                            "source": (evt.get("repo_key", "").split(":", 1)[0] if ":" in evt.get("repo_key", "") else "gitcode"),
                            "issue_id": evt.get("issue_id", ""),
                            "agent_type": evt.get("agent_type", ""),
                            "event_type": evt.get("event_type", ""),
                            "type": evt.get("event_type", ""),
                            "payload": {},
                        }
                        start_direct_agent(_execute_agent, (
                            evt.get("repo_key", ""), seq, evt.get("agent_type", ""),
                            _be, "", _evt, _new_rid, task_id,
                        ), name=f"redispatch-{seq}")
                        log.info(f"[redispatch] seq={seq} plugin: direct execution started on rid={_new_rid}")
                except Exception as e:
                    log.warning(f"[redispatch] seq={seq} direct execution trigger failed: {e}")
        else:
            requeue_task(task_id)

        try:
            from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
            if is_plugin_mode():
                from src.api.event_bus import get_event_bus, GrapeEvent, EventDomain
                from src.domains.mgmt.pipeline_config import get_node_by_tag
                scene_id = ""
                node = get_node_by_tag(scene_id, evt["agent_type"] or "") if scene_id else None
                _bus = get_event_bus()
                _redispatch_event = GrapeEvent(
                    domain=EventDomain.PIPELINE,
                    type="pipeline/node/requeued",
                    repo_key=evt["repo_key"],
                    issue_id=evt["issue_id"],
                    agent_type=evt["agent_type"],
                    seq=seq,
                    payload={"task_id": task_id, "tag": evt["agent_type"] or "",
                             "scene_id": scene_id, "node_id": node["id"] if node else evt["agent_type"]},
                )
                if _emit_redispatch_plugin_event(
                        _bus, _redispatch_event, seq=seq, task_id=task_id,
                        repo_key=evt.get("repo_key") or "",
                        issue_id=evt.get("issue_id") or "",
                        agent_type=evt.get("agent_type") or ""):
                    log.info(f"[redispatch] seq={seq} plugin: pipeline/node/requeued emitted, task={task_id}, tag={evt['agent_type']}")
        except Exception as e:
            # 事件构造/取总线等前置步骤异常同样不得静默（保持既有 WARNING 前缀，
            # 便于 Loki 既有查询口径继续命中）。
            _plugin_emit_fail("emit_error")
            log.warning(f"[redispatch] plugin event emit failed: {type(e).__name__}: {e} "
                        f"reason=emit_error seq={seq} task_id={task_id or '-'} "
                        f"repo_key={evt.get('repo_key') or '-'} "
                        f"issue_id={evt.get('issue_id') or '-'} "
                        f"agent_type={evt.get('agent_type') or '-'}")
    elif task_id and task_status == "queued":
        # queued 任务重派 → 同一事务内原子复用原任务行（更新 runtime_id 等派发目标字段）。
        # 旧实现把 queued 落入"终态/缺失"分支：enqueue 新任务 + 保留旧 queued 行 → 同一事件两个
        # 可领取副本，且回执仍返回旧 task_id。复用原行天然无双副本、无 ID 漂移；env/prompt/skill/
        # pool 快照保持首次派发原值不动（queued 行尚未执行，无漂移风险）。
        old = get_task(task_id)
        if not old:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "关联任务不存在，无法重派"})
        old, _binding_info = _refresh_task_binding(old, evt, refresh_binding)
        # 旧任务行 event_type 可能为空（历史 a2a 复派发），按事件行补真值。
        _evt_type = _evt_row_type or old.get("event_type") or ""
        try:
            from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
            _q_is_plugin = is_plugin_mode()
        except Exception:
            _q_is_plugin = False
        _q_rid = old.get("runtime_id") or 0
        # 开关开启时不识别本机直连引擎——旧的本机绑定不再有效（置 0 重新贴证 /
        # 显式失败），池内选台不回退本机，也不触发本地直跑。
        _q_hide_local = _local_engine_switch_on()
        if _q_hide_local and _runtime_is_local_direct(_q_rid):
            _q_rid = 0
        if _q_is_plugin and (old.get("pool_tag") or ""):
            # 池任务：按 tag+scope 重新选定在线引擎（与 dispatched/running 重派分支口径一致）；
            # 选不到 → runtime_id=0 贴证广播，等池内引擎 claim_by_tag 认领（语义，绑定字段不动）
            _q_pool_eids = []
            try:
                import json as _json_q
                _q_raw = old.get("pool_engine_ids") or ""
                if _q_raw:
                    _q_pool_eids = [int(x) for x in _json_q.loads(_q_raw) if x]
            except Exception:
                pass
            _q_repo = old.get("repo_key") or ""
            _q_uid = old.get("user_id") or 0
            _q_task_private = False
            try:
                from src.domains.runtime.engine.repo_dispatch_policy import repo_is_private as _qrip
                _q_task_private = bool(_q_repo and _qrip(_q_repo))
            except Exception as _e_qpriv:
                log.warning(f"redispatch: repo_is_private failed for {_q_repo}, fail-closed: {_e_qpriv}")
                _q_task_private = bool(_q_repo)
            if _q_task_private:
                _q_guard_reason = ""
                _q_guarded_eids = []
                if _q_pool_eids:
                    _q_guarded_eids, _q_guard_reason = _redispatch_private_repo_loop_guard_pool(
                        _q_pool_eids, _q_repo,
                        issue_id=old.get("issue_id") or "",
                        agent_type=old.get("agent_type") or "",
                        user_id=_q_uid, seq=seq,
                        context=f"[redispatch] seq={seq} queued plugin")
                else:
                    from src.domains.runtime.engine.repo_dispatch_policy import private_repo_loop_scene
                    from src.domains.runtime.engine.engine_select import private_repo_scene_pool_ids
                    _q_lscene, _q_lscene_uid, _q_lscene_err = private_repo_loop_scene(
                        _q_repo, issue_id=old.get("issue_id") or "")
                    if _q_lscene_err:
                        _q_guard_reason = _q_lscene_err
                    else:
                        _q_guarded_eids, _q_guard_reason, _ = private_repo_scene_pool_ids(
                            _q_lscene, old.get("agent_type") or "", _q_repo,
                            user_id=_q_uid or _q_lscene_uid,
                            issue_creator=old.get("issue_creator") or old.get("actor") or "")
                if not _q_guarded_eids:
                    _q_guard_reason = _q_guard_reason or "private_repo_unbound_engine"
                    raise HTTPException(status_code=409, detail={
                        "code": 409,
                        "message": (f"私有仓库 {_q_repo} 重派需 Loop 指定专属 workagent："
                                    f"未解析到可用专属池（reason_code={_q_guard_reason}）"),
                        "error_code": _q_guard_reason,
                        "reason_code": _q_guard_reason,
                    })
                _q_pool_eids = _q_guarded_eids
            if _q_pool_eids:
                _q_ph = ",".join("?" * len(_q_pool_eids))
                _q_scope_extra = f" AND ar.id IN ({_q_ph})"
                _q_scope_params = list(_q_pool_eids)
            else:
                _q_bare = _q_repo.split(":", 1)[1] if ":" in _q_repo else _q_repo
                _q_scope_extra, _q_scope_params = _engine_scope_extra(_q_bare, _q_uid)
            try:
                with db_lock:
                    cq = db.cursor()
                    from src.domains.runtime.pipeline.redispatch_flow import (
                        _redispatch_select_engine_row as _q_select_row)
                    _q_row, _q_sel_info = _q_select_row(
                        cq, old.get("pool_tag"), _q_scope_extra, _q_scope_params,
                        require_remote=True,
                        allow_local_fallback=not _q_hide_local and not _q_task_private)
                    if _q_sel_info:
                        _binding_info["engine_selection"] = _q_sel_info
                if _q_row:
                    _q_rid = _q_row[0]
                else:
                    _q_rid = 0
                    if _q_hide_local:
                        log.warning(
                            f"[redispatch] seq={seq} queued reuse: no remote engine with "
                            f"tag={old.get('pool_tag')} (engine_unavailable); local engine "
                            f"recognition disabled by disable_recognize_local_engine, runtime_id=0")
            except Exception:
                pass
        else:
            if not _q_rid:
                try:
                    with db_lock:
                        cqs = db.cursor()
                        cqs.execute("SELECT runtime_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?",
                                    (old.get("repo_key") or "", old.get("agent_type") or ""))
                        _q_sr = cqs.fetchone()
                        if _q_sr and _q_sr[0]:
                            _q_rid = _q_sr[0]
                except Exception:
                    pass
            try:
                from src.domains.runtime.engine.engine_select import pick_engine
                _q_rid = pick_engine(old.get("repo_key") or "", old.get("agent_type") or "",
                                     fallback_runtime_id=_q_rid) or 0
            except Exception:
                _q_rid = old.get("runtime_id") or 0
                if _q_hide_local and _runtime_is_local_direct(_q_rid):
                    _q_rid = 0
            if not _q_rid and not _q_is_plugin:
                raise HTTPException(status_code=409, detail={"code": 409, "message": "无可用引擎，无法重派"})
        if _q_rid:
            _q_guard_rid, _q_guard_reason = _redispatch_private_repo_loop_guard_runtime(
                _q_rid, old.get("repo_key") or "",
                issue_id=old.get("issue_id") or "",
                agent_type=old.get("agent_type") or "",
                user_id=old.get("user_id") or 0, seq=seq,
                pool_engine_ids=old.get("pool_engine_ids") or "",
                pool_selector=old.get("pool_selector") or "",
                context=f"[redispatch] seq={seq} queued")
            if _q_guard_reason:
                _q_rid = 0
                log.warning(
                    f"[redispatch] seq={seq} queued: private repo guard rejected "
                    f"runtime reason_code={_q_guard_reason}")
        # 原子收敛：单事务校验仍为 queued 并复用原任务行（防领取竞态；被领取 → 409，无半状态）
        with db_lock:
            cq = db.cursor()
            cq.execute(
                "UPDATE agent_tasks SET runtime_id=?, started_at=NULL, completed_at=NULL, exit_code=NULL "
                "WHERE id=? AND status='queued'",
                (_q_rid, task_id))
            _q_reused = cq.rowcount > 0
            if _q_reused:
                _apply_refreshed_binding_to_row(cq, task_id, old, _binding_info)
            db.commit()
        if not _q_reused:
            raise HTTPException(status_code=409, detail={"code": 409,
                "message": "任务刚被引擎领取（状态已流转），请稍后重试重派"})
        log.info(f"[redispatch] seq={seq} queued reuse: task {task_id} reassigned rid={_q_rid}")
        # 本机 direct 引擎（cid=0 且 rid>0）→ 直接触发执行，复用行无需 worker 认领
        # （：开关开启时不识别本机直连 → 不触发本地直跑）
        if _q_rid > 0 and not _q_hide_local:
            try:
                from src.domains.runtime.engine.service import runtime_credential_id
                if (runtime_credential_id(_q_rid) or 0) == 0:
                    from src.domains.runtime.engine.direct_executor import _execute_agent, start_direct_agent
                    from src.domains.runtime.engine.engine_select import engine_name as _en
                    from src.kernel.repo_key import from_repo_key as _frk
                    _q_be = _en(_q_rid) or ""
                    _q_rk = old.get("repo_key") or ""
                    _q_evt = {
                        "repo_key": _q_rk,
                        "repository": _frk(_q_rk),
                        "source": (_q_rk.split(":", 1)[0] if ":" in _q_rk else "gitcode"),
                        "issue_id": old.get("issue_id") or "",
                        "agent_type": old.get("agent_type") or "",
                        "event_type": _evt_type,
                        "type": _evt_type,
                        "payload": {},
                    }
                    start_direct_agent(_execute_agent, (
                        _q_rk, seq, old.get("agent_type") or "", _q_be, old.get("skill") or "",
                        _q_evt, _q_rid, task_id,
                    ), name=f"redispatch-{seq}")
                    log.info(f"[redispatch] seq={seq} queued reuse: direct execution started on rid={_q_rid}")
            except Exception as e:
                log.warning(f"[redispatch] seq={seq} queued reuse direct trigger failed: {e}")
        _effective_task_id = task_id
        _effective_engine_id = _q_rid
    else:
        # 终态/缺失 → 复用原 task 快照参数新建任务（新 task_id，清空 runtime_session_id）
        from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
        if task_id:
            old = get_task(task_id)
            _prompt_source = "snapshot"
            _fallback_missed_reason = ""
            _prior_task_id = (old.get("id") or task_id) if old else task_id
            if old and not (old.get("prompt") or "").strip():
                def _history_prompt_lookup(_event_seq):
                    with db_lock:
                        c4 = db.cursor()
                        c4.execute(
                            "SELECT id FROM agent_tasks WHERE event_seq=? AND prompt != '' AND prompt IS NOT NULL "
                            "ORDER BY created_at DESC LIMIT 1",
                            (_event_seq,)
                        )
                        _good_row = c4.fetchone()
                    if not _good_row:
                        return None
                    return get_task(_good_row[0])

                old, _prompt_source, _fallback_missed_reason = _resolve_redispatch_prompt(
                    evt, old, _history_prompt_lookup)
                if _prompt_source == "event_payload":
                    log.info(f"[redispatch] seq={seq} rebuilt prompt from event payload "
                             f"(prior_task_id={_prior_task_id}, chars={len(old.get('prompt') or '')})")
                elif _prompt_source == "snapshot":
                    log.info(f"[redispatch] seq={seq} recovered prompt from historical task "
                             f"(prior_task_id={_prior_task_id})")
                if _prompt_source == "none":
                    log.warning(f"[redispatch] seq={seq} prompt rebuild missed "
                                f"(prior_task_id={_prior_task_id}, "
                                f"reason={_fallback_missed_reason or 'unknown'})")
            if old:
                # 终态重建前按 refresh_binding 刷新 skill/prompt 快照。
                old, _binding_info = _refresh_task_binding(old, evt, refresh_binding)
                _sid = old.get("issue_session_id") or ""
                _env = {}
                # ===== 改动1：重派贴证 — 绑定从 issue 场景重读（不抄旧任务快照）=====
                # 终态重建的新任务此前不带 pool_engine_ids：绑定引擎查询瞬时落空 → _rid=0
                # 按「场景现行配置」成对解析——只重读 id 池 + 透传旧快照 selector 会让场景改模式后的
                _pool_253 = ""
                _pool_253_authoritative = False
                _pool_ids_253, _pool_uids_253, _rp_sel_253, _scene_253, _scene_uid_253, _auth_253 = \
                    _redispatch_pool_columns(old)
                # 开关开启时不识别本机直连引擎——旧绑定/贴证链不得再把任务
                # 落到 credential_id=0 行并直跑（本机 local_claimer 已停止认领）。
                _hide_local_engine_253 = _local_engine_switch_on()
                if _pool_ids_253 is None:
                    from src.domains.runtime.pipeline.event_pipeline import _fail_scene_all_offline
                    _fail_scene_all_offline(seq, _scene_253, old.get("agent_type") or "",
                                            context="Redispatch", repo_key=old.get("repo_key") or "")
                    _msg_541 = "场景绑定的引擎全部离线，无法重派（请检查引擎在线状态）"
                    try:
                        from src.domains.runtime.engine.engine_select import scene_dispatch_failure_reason
                        _msg_541 = scene_dispatch_failure_reason(
                            _scene_253, old.get("agent_type") or "",
                            repo_key=old.get("repo_key") or "",
                            user_id=_scene_uid_253) or _msg_541
                    except Exception:
                        pass
                    raise HTTPException(status_code=409, detail={
                        "code": 409,
                        "message": _msg_541})
                _pool_253 = _pool_ids_253 or ""
                _pool_253_authoritative = _auth_253
                if refresh_binding and _auth_253:
                    # 场景权威重读成功 → engine 绑定来源标 refreshed。
                    _binding_info["engine_source"] = "refreshed"
                _pool_log_253 = _redispatch_pool_log_line(old, _rp_sel_253, _pool_253, _scene_253)
                if _pool_log_253:
                    log.info(f"[redispatch] seq={seq} {_pool_log_253}")
                # selector 轨入队前零命中校验（与首次派发 _scene_pool_gate 同尺）：命中 0 台
                # 健康引擎则不入队、事件立即 failed + 409，而不是 queued 挂到 120s 降级判死。
                if _rp_sel_253:
                    _sel_dead_253 = _redispatch_selector_zero_hit(
                        _rp_sel_253, old.get("agent_type") or "",
                        repo_key=old.get("repo_key") or "", user_id=_scene_uid_253,
                        scene_id=_scene_253 or "")
                    if _sel_dead_253:
                        from src.domains.runtime.pipeline.event_pipeline import _fail_event as _fail_evt_sel
                        _fail_evt_sel(seq, _sel_dead_253,
                                      diag={"code": "SELECTOR_NO_ENGINE",
                                            "target_stage": "redispatch"})
                        raise HTTPException(status_code=409, detail={
                            "code": 409, "message": _sel_dead_253})
                # 重派时重新解析路由：旧 task 快照的 runtime_id 可能为 0（120s 超时回收产物）。
                # fallback 链：task.runtime_id → session.runtime_id → 拒派。
                _rid = old.get("runtime_id") or 0
                # 开关开启时旧的本机直连绑定失效（置 0 → 重新贴证 / 显式失败，
                # 绝不把任务交给已停止认领的本机并直跑）。
                if _hide_local_engine_253 and _runtime_is_local_direct(_rid):
                    _rid = 0
                # [ selector 重派修复 2026-11-11 ②贴证旁路] selector 任务跳过贴证链
                # （old.runtime_id→session→pick_engine 全程无视 selector 圈池，实测 selector
                # 任务重派被贴证到本机 global 引擎并直跑，claim 侧 selector 守卫被完全旁路）。
                # _rid=0 = 贴证广播合法结局（守卫只入队不直跑），入队后由 claim_by_tag
                # 的 selector 守卫（service._selector_guard_blocks）圈池认领——与首次派发同尺。
                # [ 补漏第二轮] 贴证闸门一律按**生效池模式**判定（selector 生效 /
                # 场景权威 id 池），不再看旧任务快照 old.get("pool_selector")：
                #   D-1 selector 生效但快照 selector 空 → 旧键放行 session/pick_engine/tag 贴证，

                #       任务被钉在池外引擎（selector 守卫 fail-closed）→ 卡死；
                #   D-2 场景切 id 池且快照 selector 非空 → 旧键让三条闸门全部跳过，沿用旧
                #       runtime_id，旧引擎不在新池内 → 名单守卫 fail-closed → 卡死。
                _sel_mode_253 = bool((_rp_sel_253 or "").strip())
                _pool_only_253 = _redispatch_claims_by_pool(
                    _rp_sel_253, _pool_ids_253, _auth_253, is_plugin_mode())
                if _pool_only_253:
                    _rid = 0
                # [selector 修复补丁] _rid=0 后不得进 fallback 链（session→pick_engine 会
                # 重新选台无视圈池，实测又贴证到本机 2 直跑）——池任务保持 0 等认领
                if not _rid and not _pool_only_253:
                    # task runtime_id=0 → 查 session 主引擎
                    try:
                        with db_lock:
                            c3 = db.cursor()
                            c3.execute("SELECT runtime_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?",
                                       (old.get("repo_key") or "", old.get("agent_type") or ""))
                            _sr = c3.fetchone()
                            if _sr and _sr[0]:
                                _rid = _sr[0]
                    except Exception:
                        pass
                # [selector 修复补丁] 无条件 pick_engine 也会覆盖 _rid → selector 任务跳过
                if not _pool_only_253:
                    try:
                        from src.domains.runtime.engine.engine_select import pick_engine
                        _rid = pick_engine(old.get("repo_key") or "", old.get("agent_type") or "", fallback_runtime_id=_rid) or 0
                    except Exception:
                        _rid = 0
                # Plugin mode: prefer an engine that has the matching tag + scope isolation
                # pool_engine_ids 非空 → 限定场景绑定的引擎列表（与首次派发一致）
                # pool_engine_ids 为空 → 加 scope 过滤（与 claim_by_tag 对齐）
                # 改动1：重读绑定 authoritative 时以场景为准（快照里的 pool 残值可能已被
                # 撕证/中间代任务写空，以旧快照过滤会回到"凭运气"）；无绑定时才看快照值（兼容空场景）。
                # 场景权威 id 池轨仍走这里（本机直跑路径）：下方在 _pool_253 名单内定向
                # 贴证，不会落到池外；selector 轨才整段跳过（保持 _rid=0 由 selector 守卫认领）。
                if is_plugin_mode() and old.get("pool_tag") and not _sel_mode_253:
                    # [selector 修复补丁] tag-SQL 贴证同样无视圈池 → selector 任务跳过（保持 _rid=0 等认领）
                    try:
                        _old_pool_eids = []
                        import json as _json_pe2
                        if _pool_253_authoritative:
                            if _pool_253:
                                _old_pool_eids = [int(x) for x in _json_pe2.loads(_pool_253) if x]
                            else:
                                _old_pool_eids = []
                        else:
                            try:
                                _raw = old.get("pool_engine_ids") or ""
                                if _raw:
                                    _old_pool_eids = [int(x) for x in _json_pe2.loads(_raw) if x]
                            except Exception:
                                pass
                        _old_repo = old.get("repo_key") or ""
                        _old_uid = old.get("user_id") or 0
                        if _old_pool_eids:
                            _ph2 = ",".join("?" * len(_old_pool_eids))
                            _scope_extra2 = f" AND ar.id IN ({_ph2})"
                            _scope_params2 = list(_old_pool_eids)
                        else:
                            _repo_bare2 = _old_repo.split(":", 1)[1] if ":" in _old_repo else _old_repo
                            _scope_extra2, _scope_params2 = _engine_scope_extra(_repo_bare2, _old_uid)
                        with db_lock:
                            c3 = db.cursor()
                            from src.domains.runtime.pipeline.redispatch_flow import (
                                _redispatch_select_engine_row)
                            _tagged_row, _tagged_sel_info = _redispatch_select_engine_row(
                                c3, old.get("pool_tag"), _scope_extra2, _scope_params2,
                                require_remote=_hide_local_engine_253,
                                allow_local_fallback=not _hide_local_engine_253)
                            if _tagged_row:
                                _rid = _tagged_row[0]
                            if _tagged_sel_info:
                                _binding_info["engine_selection"] = _tagged_sel_info
                    except Exception:
                        pass
                if not _rid and not is_plugin_mode():
                    raise HTTPException(status_code=409, detail={"code": 409, "message": "无可用引擎，无法重派"})
                try:
                    from src.domains.runtime.engine.service import runtime_credential_id
                    _cid = runtime_credential_id(_rid) or 0
                except Exception:
                    _cid = -1
                _is_local_direct = (_cid == 0) and not _hide_local_engine_253
                try:
                    from src.domains.runtime.pipeline.event_pipeline import get_agent_workdir
                    _cwd = get_agent_workdir(old.get("repo_key") or "", old.get("agent_type") or "",
                                            old.get("issue_id") or "", _task_pr_number(old))
                except Exception:
                    _cwd = old.get("cwd") or ""

                # Always enqueue (stores full prompt + env), then trigger direct if local
                # 重派丢 env 修复（2026-10-10 事故）：复用正常入队的 env 组装，不再传空 env_extra
                # PR 订阅事件的 scene_id 列即订阅场景，作为 override 传入防止
                # 重派 env 被重新解析回 Issue 场景；普通事件 scene_id 与 issue_id 解析同值
                from src.domains.runtime.pipeline.event_pipeline import build_task_env as _bte
                # 旧任务行 event_type 可能为空（历史 a2a 复派发），按事件行补真值。
                _evt_type = _evt_row_type or old.get("event_type") or ""
                _rebuild_env = _bte(repo_key=old.get("repo_key") or "",
                                    agent_type=old.get("agent_type") or "",
                                    issue_id=old.get("issue_id") or "",
                                    runtime_id=_rid,
                                    account=old.get("account") or "",
                                    issue_number=old.get("issue_id") or "",
                                    scene_id_override=_redispatch_scene_override(evt),
                                    event_type=_evt_type, evt=evt)
                # 把 prompt 来源/兜底失败原因随任务下发，依赖校验在
                # BLOCKED_CONFIG 时据此输出 prompt_source / fallback_missed_reason
                # 诊断（env_extra 值必须是字符串，故用 JSON 文本）。
                try:
                    if isinstance(_rebuild_env, dict):
                        _rebuild_env["_GRAPE_PROMPT_DIAG"] = _json.dumps({
                            "prompt_source": _prompt_source,
                            "fallback_missed_reason": _fallback_missed_reason,
                        }, ensure_ascii=False)
                except Exception as _pde:
                    log.warning(f"[redispatch] seq={seq} prompt diag inject failed: {_pde}")
                # 失败不吞——终态重建入队三段式收口（异常/未入队显式
                # 409/500 + 后置校验；字段组装收敛 _build_enqueue_kwargs 单一来源）
                # pool 三字段按 [ 补漏 2026-11-18] 成对解析口径透传
                # （selector 模式=id 池空；id/uid 模式=selector 空），快照 selector
                # 原样透传会让场景改模式后的重派任务互斥死锁或退化成广播。
                _new_task_id = _enqueue_task_verified(
                    seq, **_build_enqueue_kwargs(
                        old, runtime_id=_rid, cwd=_cwd, env_extra=_rebuild_env,
                        issue_session_id=_sid, plugin=is_plugin_mode(),
                        pool_engine_ids=_pool_ids_253,
                        pool_selector=_rp_sel_253,
                        pool_explicit=(1 if (_pool_253_authoritative and _pool_ids_253) else None),
                        event_type=_evt_type))
                # QA Spec-2：出口防御守卫——收口被旁路/契约破坏（返回空）
                # 直落出口时，先于 reset_event_terminal 与幂等时间戳触发 500，事件保持
                # 原终态语义，不再产生「悬挂 running + 500」。
                if not _new_task_id:
                    raise HTTPException(status_code=500, detail={"code": 500,
                        "message": f"重派出出口缺少有效任务 id（seq={seq}，入队收口被旁路）"})
                _effective_task_id = _new_task_id
                _effective_engine_id = _rid
                # （QA 第二轮）：旧任务快照交给回执，retry_preview 基于
                # 旧任务生成（historical_attempts / 幂等键不随新任务归零）。
                _prior_task = old
                # 仅当被重派的旧任务**本身带 resume-from-cascade 标记**
                # （即系统 report_missing 级联取消，而非用户主动终止）时，才给新任务
                # 补写同一溯源标记。用户取消的旧任务无标记 → 新任务照常执行但不复活。
                if (task_status or "") == "cancelled":
                    try:
                        from src.domains.runtime.engine import cascade_resume as _cr
                        if _cr.task_has_resume_marker_by_id(task_id):
                            _cr.mark_resume_from_cascade(
                                _new_task_id,
                                reason=f"redispatch of cascade-cancelled task {task_id}",
                                trigger="events_redispatch", only_cancelled=False)
                    except Exception as _cme:  # noqa: BLE001 - 标记失败不阻断重派
                        log.warning(f"[redispatch] seq={seq} mark resume-from-cascade failed: {_cme}")
                # If local direct engine, trigger direct execution (no worker will claim)
                # 改动1 守卫：_rid=0 时禁止触发直跑。runtime_credential_id(0) 返回 None，
                # None or 0 → _cid=0 → _is_local_direct 误判 True → 空 engine_id=0 直跑。
                # 现贴证广播下 _rid=0 是合法结局（等绑定引擎认领），必须只入队不直跑。
                if _is_local_direct and _new_task_id and _rid > 0:
                    try:
                        from src.domains.runtime.engine.direct_executor import _execute_agent, start_direct_agent
                        from src.domains.runtime.engine.engine_select import engine_name as _en
                        from src.kernel.repo_key import from_repo_key as _frk
                        _be = _en(_rid) or ""
                        _skill_name = old.get("skill") or ""
                        _rk = old.get("repo_key") or ""
                        _evt = {
                            "repo_key": _rk,
                            "repository": _frk(_rk),
                            "source": (_rk.split(":", 1)[0] if ":" in _rk else "gitcode"),
                            "issue_id": old.get("issue_id") or "",
                            "agent_type": old.get("agent_type") or "",
                            "event_type": _evt_type,
                            "type": _evt_type,
                            "payload": {},
                        }
                        start_direct_agent(_execute_agent, (
                            old.get("repo_key") or "", seq, old.get("agent_type") or "",
                            _be, _skill_name, _evt, _rid, _new_task_id,
                        ), name=f"redispatch-{seq}")
                        log.info(f"[redispatch] seq={seq} direct execution started on rid={_rid}")
                    except Exception as e:
                        log.warning(f"[redispatch] seq={seq} direct execution failed: {e}")
            else:
                raise HTTPException(status_code=404, detail={"code": 404, "message": "关联任务不存在，无法重派"})
        else:
            # 无关联任务（引擎不可用时未创建 task 快照的历史事件）
            _event_type = evt.get("event_type", "unknown")


            _issue_id = evt.get("issue_id", "") or ""
            _scene_id = evt.get("scene_id", "") or ""
            if _event_type == "a2a_event" and _issue_id.startswith("#pr_") and _scene_id:
                try:
                    from src.domains.runtime.pipeline.event_pipeline import _dispatch_pr_subscription_redispatch
                    _res = _dispatch_pr_subscription_redispatch(evt, seq, _scene_id)
                    if _res:
                        log.info(f"[redispatch] seq={seq} PR subscription re-dispatch ok, scene={_scene_id}")
                        try:
                            from src.domains.mgmt.public import set_meta_value as _smv
                            import time as _tm
                            _smv(f"redispatch:{seq}", str(_tm.time()))
                        except Exception:
                            pass
                        from src.domains.runtime.event_store import mark_event_redispatch_of as _mark_redisp
                        _mark_redisp(seq, seq)
                        return _redispatch_success(None, seq,
                                                   note="重派走事件重建（同 seq 重入），无新 agent 任务",
                                                   **_redispatch_binding_extra(_binding_info))
                    else:
                        raise HTTPException(status_code=409, detail={"code": 409,
                            "message": "重派失败：PR订阅场景引擎不可用或无QA节点"})
                except HTTPException:
                    raise
                except Exception as e:
                    log.warning(f"[redispatch] seq={seq} PR subscription re-dispatch failed: {e}")
                    raise HTTPException(status_code=500, detail={"code": 500, "message": f"重派异常: {str(e)[:100]}"})

            if _event_type == "a2a_event":
                # 候选探测 + 错误逐档映射已收敛到 _redispatch_a2a_event。
                _a2a_res = _redispatch_a2a_event(seq, evt)
                _a2a_res.update(_redispatch_binding_extra(_binding_info))
                return _a2a_res

            # 非 A2A 事件：从 events 表恢复参数重走 run_pipeline
            # 构建最小 webhook evt，复用 run_pipeline 路由+引擎选择+入队/执行
            try:
                from src.domains.runtime.pipeline.event_pipeline import run_pipeline as _rp
                _payload = evt.get("payload_raw") or evt.get("payload") or "{}"
                if isinstance(_payload, str):
                    try:
                        _payload = _json.loads(_payload)
                    except Exception:
                        _payload = {}
                _event_type = evt.get("event_type", "unknown")
                _fake_raw = _json.dumps(_payload).encode() if isinstance(_payload, dict) else b"{}"
                _header_map = {"issue_opened": "Issue Hook", "issue_updated": "Issue Hook",
                               "issue_comment": "Note Hook", "pull_request_merged": "Merge Request Hook",
                               "pull_request_opened": "Merge Request Hook", "push": "push"}
                _header = _header_map.get(_event_type, _event_type)
                _rp_result = _rp(_fake_raw, {"X-GitCode-Event": _header},
                                 account=evt.get("account", ""), repo_key_override=evt.get("repo_key", ""),
                                 replay=True,
                                 self_loop_clear_bypass=(
                                     _self_loop_replay_bypass(evt) if _clear_authorized else None))
                if _rp_result.get("ok"):
                    log.info(f"[redispatch] seq={seq} re-run_pipeline ok, new seq={_rp_result.get('seq')}")
                    _mark_event_redispatched(seq, _rp_result.get("seq", 0), "run_pipeline")
                    try:
                        from src.domains.mgmt.public import set_meta_value as _smv
                        import time as _tm
                        _smv(f"redispatch:{seq}", str(_tm.time()))
                    except Exception:
                        pass
                    from src.domains.runtime.event_store import mark_event_redispatch_of as _mark_redisp
                    _mark_redisp(_rp_result.get("seq", 0) or seq, seq)
                    return _redispatch_success(None, _rp_result.get("seq", 0), original_seq=seq,
                                               note="重派走 run_pipeline 事件重建，无新 agent 任务",
                                               **_redispatch_binding_extra(_binding_info))
                else:
                    raise HTTPException(status_code=409, detail={"code": 409,
                        "message": f"重派失败：run_pipeline 未成功（{_rp_result.get('event_type', 'unknown')}）"})
            except HTTPException:
                raise
            except Exception as e:
                log.warning(f"[redispatch] seq={seq} re-run_pipeline failed: {e}")
                raise HTTPException(status_code=500, detail={"code": 500, "message": f"重派异常: {str(e)[:100]}"})

    # 4) 事件状态回写 running（redispatch 语义：重置终态，允许重跑成功后 complete 覆盖）
    from src.domains.runtime.event_store import reset_event_terminal
    reset_event_terminal(seq)

    # 人工重派后重签任务级 tk_，不复用旧任务快照 token。
    from src.domains.runtime.engine.service import reissue_task_session_token
    _tok_reissue = reissue_task_session_token(_effective_task_id, clear_on_failure=False)

    # 5) 记录幂等时间戳
    try:
        from src.domains.mgmt.public import set_meta_value
        import time as _time
        set_meta_value(f"redispatch:{seq}", str(_time.time()))
    except Exception:
        pass

    log.info(f"[redispatch] seq={seq} binding source={_binding_info.get('binding_source')} "
             f"skill={_binding_info.get('effective_skill') or '-'} "
             f"engine={_effective_engine_id or '-'} "
             f"engine_source={_binding_info.get('engine_source') or '-'} "
             f"degraded={int(bool(_binding_info.get('binding_degraded')))}")
    log.info(f"[redispatch] seq={seq} repo={evt['repo_key']} agent={evt['agent_type']} task={_effective_task_id} by={user.get('username','')}")
    _mark_reissue_success(seq)
    # 回执真实——只返回真实任务 id；空则 None（附 note），不再 "(new)" 占位
    if not _effective_task_id:
        return _redispatch_success(None, seq,
                                   note="重派未产生新 agent 任务（事件级/引导级重建路径）",
                                   token_reissued=bool(_tok_reissue.get("token")),
                                   token_snapshot=_tok_reissue.get("snapshot"),
                                   **_redispatch_binding_extra(_binding_info, _effective_engine_id))
    return _redispatch_success(_effective_task_id, seq,
                               prior_task=_prior_task,
                               token_reissued=bool(_tok_reissue.get("token")),
                               token_snapshot=_tok_reissue.get("snapshot"),
                               **_redispatch_binding_extra(_binding_info, _effective_engine_id))



class ConversationMessage(BaseModel):
    message: str


class KnowledgeBody(BaseModel):
    scope: str = "issue"
    content: str = ""
    status: str = "accepted"


class A2ARedoBody(BaseModel):
    agent: str = ""
    exclude_event_seq: int = 0


@router.get("/{seq}/a2a-redo/scene", operation_id="events_a2a_redo_scene", summary="A2A redo scene info", description="Returns scene pipeline nodes for a completed event, used by the A2A redo modal: which agents are in-scene (selectable) and the default preselected next agent.")
def a2a_redo_scene(seq: int, user: dict = Depends(require_no_session_token)):
    evt = _load_event(seq)
    from src.api.deps import guard_repo_read
    if evt.get("repo_key"):
        guard_repo_read(user, "repo.pipeline.read", evt.get("repo_key", "") or "")
    issue_id = (evt.get("issue_id") or "").lstrip("#")
    repo_key = evt.get("repo_key", "") or ""
    agents_in_scene: list = []
    next_agent = ""
    upstream_agents: list = []
    if issue_id and not issue_id.startswith("pr_"):
        try:
            from src.domains.runtime.routes.webhook import _scene_node_check
            _ck = _scene_node_check(repo_key, issue_id, evt.get("agent_type") or "")
            agents_in_scene = [n.get("id") for n in (_ck.get("nodes") or []) if n.get("id")]
            _cur = evt.get("agent_type") or ""
            for _n in (_ck.get("nodes") or []):
                if _n.get("id") == _cur and _n.get("next"):
                    _nx = _n.get("next")
                    if _nx in ("vod", "issue", "coding", "qa", "sre"):
                        next_agent = _nx
                    break
        except Exception as e:
            log.warning(f"[a2a-redo] scene check failed: {e}")
        try:
            from src.kernel.session_manager import db_lock
            db = _rt_db
            with db_lock:
                _c = db.cursor()
                _c.execute(
                    "SELECT DISTINCT agent_type FROM events WHERE repo_key=? AND issue_id=? AND status='completed' AND agent_type IN ('vod','issue','coding','qa','sre')",
                    (repo_key, f"#{issue_id}"))
                upstream_agents = [r[0] for r in _c.fetchall()]
        except Exception as e:
            log.warning(f"[a2a-redo] upstream check failed: {e}")
    return {"scene_id": evt.get("scene_id") or "default", "agents_in_scene": agents_in_scene, "next_agent": next_agent, "upstream_agents": upstream_agents}


@router.post("/{seq}/a2a-redo", operation_id="events_a2a_redo", summary="A2A redo (manual handoff)", description="Manually re-sends a downstream A2A handoff for a completed or cancelled event whose agent did not actually hand off. Does NOT touch the original event/task (unlike redispatch); simply creates a new a2a_event via the standard A2A path.")
@audited
async def a2a_redo_event(seq: int, body: A2ARedoBody, user: dict = Depends(require_no_session_token)):
    _capture_plugin_main_loop()
    import time as _time
    agent_name = (body.agent or "").strip()
    if agent_name not in ("vod", "issue", "coding", "qa", "sre"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "无效的目标 Agent"})

    _guard_trace_target(seq)
    evt = _load_event(seq)
    if evt.get("status") not in ("completed", "cancelled"):
        raise HTTPException(status_code=409, detail={"code": 409, "message": "仅已完成或已取消事件可补发 A2A（运行中防双跑，失败请用重新派发）"})
    issue_id = (evt.get("issue_id") or "").lstrip("#")
    if not issue_id or issue_id.startswith("pr_"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "事件无关联 Issue，无法 A2A 补发"})

    from src.api.deps import check_repo_write_access
    check_repo_write_access(user, evt.get("repo_key", "") or "", "repo.task.cancel")

    from src.domains.mgmt.public import get_meta_value, set_meta_value
    _mk = f"a2a-redo:{seq}:{agent_name}"
    _last = get_meta_value(_mk) or ""
    if _last and (_time.time() - float(_last or 0)) < 30:
        raise HTTPException(status_code=409, detail={"code": 409, "message": "已补发过该 Agent，请 30s 后再试"})
    try:
        if _last and _time.time() - float(_last) < 30:
            raise HTTPException(status_code=409, detail={"code": 409, "message": "已补发过该 Agent，请 30s 后再试"})
    except ValueError:
        pass

    from src.kernel.repo_key import account_from_repo_key, from_repo_key
    repo_key = evt.get("repo_key", "") or ""
    repository = from_repo_key(repo_key)
    actor = evt.get("actor") or ""
    if not actor:
        actor = account_from_repo_key(repo_key) or repository
    _redo_user = dict(user or {})
    _redo_user["auth_type"] = "jwt"
    from src.domains.runtime.routes.webhook import a2a_endpoint, A2AHandoffBody
    _exclude_seq = int(body.exclude_event_seq or 0)
    if not _exclude_seq:
        _exclude_seq = int(seq or 0)
    _a2a_body = A2AHandoffBody(agent=agent_name, payload={
        "repository": repository,
        "account": actor,
        "issue_number": issue_id,
        "pr_number": "",
        "source_event_seq": int(seq or 0),
        "compensated_by": f"manual:{user.get('username', '')}",
        "exclude_event_seq": _exclude_seq,
        "context": f"用户手动补发 A2A[compensated_by=manual:{user.get('username', '')}]：原事件 seq={seq}（{evt.get('agent_type') or 'agent'}）已完成但未交办下游，请基于该事件结论继续处理。",
    })
    _res = await a2a_endpoint(None, _a2a_body, _redo_user)
    if not isinstance(_res, dict):
        import json as _rjson
        _raw = getattr(_res, "body", b"") or b""
        if isinstance(_raw, memoryview):
            _raw = _raw.tobytes()
        try:
            _res = _rjson.loads(bytes(_raw).decode("utf-8"))
        except Exception:
            _res = {"status": "error", "message": "A2A 返回解析失败"}

    set_meta_value(_mk, str(_time.time()))
    log.info(f"[a2a-redo] seq={seq} → agent={agent_name} by={user.get('username', '')}: {_res}")
    return _res


class FlowResetBody(BaseModel):
    to_stage: str = "vod"


def _load_event(seq: int) -> dict:
    with runtime_read(_rt_db) as c:
        try:
            c.execute(
                "SELECT seq, repo_key, issue_id, agent_type, event_type, title, result, status, payload, source, actor, scene_id, summary FROM events WHERE seq=?",
                (seq,))
            row = c.fetchone()
        except Exception:
            row = None
    if not row:
        try:
            with runtime_read(_rt_db) as c:
                c.execute("SELECT MAX(seq) FROM events")
                max_seq = c.fetchone()[0] or 0
        except Exception:
            max_seq = 0
        raise HTTPException(status_code=404, detail={"code": 404, "message": "事件未找到", "max_seq": max_seq})
    return {"seq": row[0], "repo_key": row[1], "issue_id": row[2] or "", "agent_type": row[3] or "",
            "event_type": row[4] or "", "title": row[5] or "", "result": row[6] or "", "status": row[7] or "",
            "payload": row[8] or "", "source": row[9] or "gitcode", "actor": row[10] or "",
            "scene_id": row[11] or "", "summary": row[12] or "",
            "account": row[1].replace("gitcode:", "") if row[1] else ""}


def _thread_gate(repo_key: str, issue_id: str) -> dict:
    if not issue_id:
        return {"open": True, "reason": ""}
    from src.api.session_store import get_issue_stage
    st = get_issue_stage(repo_key, issue_id) or {}
    if (st.get("stage") or "vod") == "done":
        return {"open": False, "reason": "该 Issue 流程已结束，评论已关闭"}
    return {"open": True, "reason": ""}


def _add_thread_message(anchor_seq: int, repo_key: str, issue_id: str, agent_type: str,
                        role: str, content: str, created_by: str = "",
                        task_id: str = "", generate_status: int = 0):
    from src.kernel.session_manager import db_lock
    db = _rt_db
    with db_lock:
        c = db.cursor()
        if task_id:
            c.execute(
                "INSERT INTO event_thread (anchor_seq, repo_key, issue_id, agent_type, "
                "role, content, created_by, task_id, generate_status) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (anchor_seq, repo_key, issue_id, agent_type, role, content, created_by,
                 task_id, generate_status))
        else:
            c.execute(
                "INSERT INTO event_thread (anchor_seq, repo_key, issue_id, agent_type, "
                "role, content, created_by) VALUES (?,?,?,?,?,?,?)",
                (anchor_seq, repo_key, issue_id, agent_type, role, content, created_by))
        db.commit()
        mid = c.lastrowid
    return mid


def _list_thread(anchor_seq: int, limit: int = 50) -> list:
    with runtime_read(_rt_db) as c:
        try:
            c.execute("SELECT id, role, content, created_by, created_at, task_id, generate_status "
                      "FROM event_thread WHERE anchor_seq=? ORDER BY id ASC LIMIT ?",
                      (anchor_seq, limit))
            rows = c.fetchall()
        except Exception:
            rows = []
    return [{"id": r[0], "role": r[1], "content": r[2], "created_by": r[3] or "",
             "created_at": normalize_event_time(r[4]), "task_id": r[5] or "",
             "generate_status": r[6]} for r in rows]


def _require_event_bot_token(request: Request, repo_key: str):
    token = (request.headers.get("Authorization", "") or "").replace("Bearer ", "").strip()
    if not token:
        token = request.headers.get("X-Bot-Token", "") or ""
    from src.domains.mgmt.public import get_repo_bot_token_no_global
    from src.kernel.auth_sdk.auth_token import verify_session_token_for_repo
    expected = get_repo_bot_token_no_global(repo_key) or ""
    if expected and token == expected:
        return
    if verify_session_token_for_repo(token, repo_key):
        return
    raise HTTPException(status_code=403, detail={"code": 403, "message": "invalid token"})


def _cancel_issue_tasks(repo_key: str, issue_id: str) -> int:
    from src.kernel.session_manager import db_lock
    db = _rt_db
    from src.domains.runtime.engine.service import cancel_task
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM agent_tasks WHERE repo_key=? AND issue_id=? AND status IN ('queued','dispatched','running')",
                  (repo_key, issue_id))
        ids = [r[0] for r in c.fetchall()]
    cancelled = 0
    for tid in ids:
        try:
            cancel_task(tid)
            cancelled += 1
        except Exception as _swallow_e:
            log.warning(f"_cancel_issue_tasks: swallowed exception: {_swallow_e}")
            _record_swallowed("events._cancel_issue_tasks")
    return cancelled


def _conv_env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except ValueError:
        return default


_CONV_NO_OUTPUT_TIMEOUT = _conv_env_float("CONVERSATION_NO_OUTPUT_TIMEOUT", 300.0)


class _ConvStuck(Exception):
    pass


async def _iter_with_timeout(aiter, timeout: float):
    while True:
        try:
            item = await asyncio.wait_for(aiter.__anext__(), timeout=timeout)
        except asyncio.TimeoutError:
            raise _ConvStuck() from None
        if item is None:
            return
        yield item


async def _direct_attempt(prompt, ws, session_id, repository, bot_token, anchor_seq, repo_key, agent_type, account="", backend_name="hermes"):
    from src.domains.runtime.agents.executor import consume_stream_async
    acc = ""
    new_oc = ""
    gen = consume_stream_async(
        prompt, ws, session_id=session_id, event_type="event_conversation",
        backend_name=backend_name, account=account, bot_token=bot_token,
        agent_name="Event Dialogue Agent",
        agent_label=f"[event-conv|repo:{repo_key}|seq:{anchor_seq}]",
    )
    try:
        async for evt_type, data in _iter_with_timeout(gen, _CONV_NO_OUTPUT_TIMEOUT):
            if evt_type == "text":
                t = data.get("text") if isinstance(data, dict) else str(data)
                if t:
                    acc += t
                yield ("text", t)
            elif evt_type == "reasoning":
                yield ("thinking", data.get("text") if isinstance(data, dict) else str(data))
            elif evt_type == "done" and isinstance(data, dict):
                acc = data.get("text", "") or acc
                new_oc = data.get("oc_session_id", "") or new_oc
                break
    except _ConvStuck:
        yield ("_stuck", "")
        return
    yield ("_done", {"final_text": acc, "new_oc": new_oc})


async def _run_conversation(evt: dict, user_message: str, username: str, conv_task_id: str = ""):
    from src.kernel.config import WORKSPACE_DIR
    from src.kernel.repo_key import from_repo_key
    from src.domains.mgmt.knowledge import _issue_num_from
    repo_key, agent_type, issue_id, anchor_seq = evt["repo_key"], evt["agent_type"], evt["issue_id"], evt["seq"]

    _add_thread_message(anchor_seq, repo_key, issue_id, agent_type, "user", user_message, username,
                        task_id=conv_task_id, generate_status=1 if conv_task_id else None)
    yield ("thinking", "正在连接 agent...")

    issue_num = _issue_num_from(issue_id)
    issue_sess_id = ""
    oc_session_id = ""
    if issue_num:
        from src.api.session_store import get_or_create_issue_session
        isess = get_or_create_issue_session(repo_key, agent_type, f"#{issue_num}")
        issue_sess_id = isess.get("id") or ""
        oc_session_id = isess.get("runtime_session_id") or ""
    if not oc_session_id:
        from src.kernel.session_manager import db_lock
        db = _rt_db
        with db_lock:
            c = db.cursor()
            c.execute("SELECT runtime_session_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?",
                      (repo_key, agent_type))
            row = c.fetchone()
        oc_session_id = row[0] or "" if row else ""

    from src.kernel.prompt_builder import build_conversation_prompt
    prompt, _inj_ids = build_conversation_prompt(evt, user_message, _list_thread(anchor_seq), agent_type, issue_num)

    from src.kernel.repo_key import from_repo_key
    from src.kernel.repo import Repo
    bot_token = Repo(repo_key).bot_token
    repository = from_repo_key(repo_key)
    from src.domains.runtime.pipeline.event_pipeline import resolve_actor_account
    account = resolve_actor_account(evt, repo_key)

    from src.domains.runtime.engine.service import get_execution_mode, EXEC_MODE_DIRECT, enqueue_task, wait_task_terminal, cancel_task, runtime_execution_kind
    final_text = ""
    new_oc = oc_session_id

    _conv_agent_sid = ""
    _conv_rid = 0
    from src.kernel.session_manager import db_lock as _conv_db_lock
    _conv_db = _rt_db
    with _conv_db_lock:
        c = _conv_db.cursor()
        c.execute("SELECT id, runtime_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?",
                  (repo_key, agent_type))
        _conv_row = c.fetchone()
    if _conv_row:
        _conv_agent_sid = _conv_row[0] or ""
        _conv_rid = _conv_row[1] or 0
    from src.domains.runtime.engine.repo_dispatch_policy import (
        REASON_PRIVATE_REPO_UNAVAILABLE,
        REASON_PRIVATE_REPO_UNBOUND,
        repo_is_private,
    )
    _conv_private = bool(repo_key and repo_is_private(repo_key))
    _conv_scene, _conv_scene_uid = "", 0
    _conv_fail_reason = ""
    if _conv_private:
        from src.domains.runtime.engine.repo_dispatch_policy import (
            private_repo_loop_scene,
        )
        _conv_scene, _conv_scene_uid, _conv_scene_err = private_repo_loop_scene(
            repo_key, issue_id=issue_id)
        if _conv_scene_err:
            log.warning(f"[event-conv] private repo scene resolve failed repo={repo_key} "
                        f"issue={issue_id} reason_code={_conv_scene_err}")
            _conv_fail_reason = _conv_scene_err
            _conv_kind = EXEC_MODE_DIRECT
        else:
            from src.domains.runtime.engine.engine_select import (
                pick_engine, private_repo_failure_reason, private_repo_scene_pool_ids)
            _conv_pool_ids, _conv_pool_reason, _ = private_repo_scene_pool_ids(
                _conv_scene, agent_type, repo_key, user_id=_conv_scene_uid or 0)
            if not _conv_pool_ids:
                _conv_fail_reason = _conv_pool_reason or REASON_PRIVATE_REPO_UNBOUND
                _conv_kind = EXEC_MODE_DIRECT
            else:
                _conv_pick = pick_engine(
                    repo_key, agent_type, fallback_runtime_id=_conv_rid,
                    scene_id=_conv_scene, user_id=_conv_scene_uid or 0) or 0
                if _conv_pick:
                    _conv_rid = _conv_pick
                elif _conv_rid not in _conv_pool_ids:
                    _conv_rid = _conv_pool_ids[0]
                _conv_kind = runtime_execution_kind(_conv_rid)
                if _conv_kind == EXEC_MODE_DIRECT:
                    _conv_fail_reason = private_repo_failure_reason(
                        _conv_scene, agent_type, repo_key=repo_key,
                        user_id=_conv_scene_uid or 0) or REASON_PRIVATE_REPO_UNAVAILABLE
                    if _conv_fail_reason == REASON_PRIVATE_REPO_UNBOUND:
                        _conv_fail_reason = REASON_PRIVATE_REPO_UNAVAILABLE
    else:
        _conv_kind = runtime_execution_kind(_conv_rid) if _conv_rid else EXEC_MODE_DIRECT

    if _conv_kind != EXEC_MODE_DIRECT:
        yield ("thinking", "任务已入队，等待 worker 执行...")
        runtime_id = _conv_rid
        agent_sid = _conv_agent_sid
        if agent_sid:
            from src.kernel.config import SKILLS_DIR, resolve_official_skill_path
            event_dialogue_path = resolve_official_skill_path("event-dialogue") \
                or os.path.join(SKILLS_DIR, "event-dialogue", "SKILL.md")
            from src.domains.runtime.pipeline.event_pipeline import get_agent_workdir
            ws = get_agent_workdir(repo_key, agent_type, issue_id)
            os.makedirs(ws, exist_ok=True)
            if not _conv_private:
                try:
                    from src.domains.runtime.engine.engine_select import pick_engine
                    runtime_id = pick_engine(
                        repo_key, agent_type, fallback_runtime_id=runtime_id or 0) or 0
                except Exception as _conv_pick_e:
                    log.warning(f"[event-conv] pick_engine failed repo={repo_key}: {_conv_pick_e}")
                    runtime_id = 0
            if not runtime_id:
                if _conv_private:
                    _conv_fail_reason = _conv_fail_reason or REASON_PRIVATE_REPO_UNAVAILABLE
                    final_text = (f"（对话执行失败：私有仓库 {repo_key} 未绑定可用专属 workagent"
                                  f"（reason_code={_conv_fail_reason}））")
                else:
                    from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
                    if not is_plugin_mode():
                        final_text = "（对话执行失败：无可用引擎/会话）"
            else:
                from src.domains.runtime.pipeline.event_pipeline import build_task_env as _bte
                _conv_env = _bte(repo_key=repo_key, agent_type=agent_type,
                                 issue_id=issue_id or "", runtime_id=runtime_id or 0,
                                 account=account,
                                 issue_number=issue_id or "",
                                 event_type="event_conversation")
                tid = enqueue_task(
                    agent_session_id=agent_sid, runtime_id=runtime_id, prompt=prompt, cwd=ws,
                    runtime_session_id=oc_session_id,
                    issue_session_id=issue_sess_id,
                    event_type="event_conversation",
                    repo_key=repo_key, agent_type=agent_type,
                    skill="event-dialogue",
                    skill_path=event_dialogue_path,
                    account=account, repo_gitcode_token=bot_token,
                    issue_id=issue_id or "#0",
                    env_extra=_conv_env,
                    pool_agent_type=agent_type if not runtime_id else "",
                )
                task = None
                failed = False
                try:
                    task = await wait_task_terminal(tid, timeout=300.0)
                except TimeoutError:
                    failed = True
                    cancel_task(tid)
                    final_text = "（对话执行超时，请稍后重试）"
                except Exception as e:
                    failed = True
                    cancel_task(tid)
                    final_text = f"（对话执行失败：{e}）"
                if failed and issue_sess_id:
                    from src.api.session_store import update_issue_session
                    update_issue_session(issue_sess_id, runtime_session_id="")
                if task and not final_text:
                    final_text = task.get("result_text") or ""
                    try:
                        import json as _json
                        usage = _json.loads(task.get("usage_json") or "{}") or {}
                        new_oc = usage.get("session_id") or oc_session_id
                    except Exception:
                        pass
        else:
            final_text = "（对话执行失败：无可用 runtime/会话）"
    else:
        if _conv_private:
            _conv_fail_reason = _conv_fail_reason or REASON_PRIVATE_REPO_UNAVAILABLE
            final_text = (f"（对话执行失败：私有仓库 {repo_key} 禁止本机直接执行对话，"
                          f"仅允许 Loop 绑定的专属 workagent 执行"
                          f"（reason_code={_conv_fail_reason}））")
        else:
            from src.domains.runtime.pipeline.event_pipeline import get_agent_workdir
            ws = get_agent_workdir(repo_key, agent_type, issue_id)
            os.makedirs(ws, exist_ok=True)
            result = None
            async for kind, data in _direct_attempt(prompt, ws, oc_session_id, repository,
                                                    bot_token, anchor_seq, repo_key, agent_type,
                                                    account=account):
                if kind == "_stuck":
                    yield ("thinking", "对话执行异常，正在重置会话重试...")
                elif kind == "_done":
                    result = data
                else:
                    yield (kind, data)
            if result is None and oc_session_id:
                from src.api.session_store import update_issue_session
                if issue_sess_id:
                    update_issue_session(issue_sess_id, runtime_session_id="")
                oc_session_id = ""
                async for kind, data in _direct_attempt(prompt, ws, "", repository,
                                                        bot_token, anchor_seq, repo_key, agent_type,
                                                        account=account):
                    if kind == "_done":
                        result = data
                    elif kind != "_stuck":
                        yield (kind, data)
            if result:
                final_text = result.get("final_text") or ""
                new_oc = result.get("new_oc") or ""

    if new_oc and new_oc != oc_session_id and issue_sess_id:
        from src.api.session_store import update_issue_session
        update_issue_session(issue_sess_id, runtime_session_id=new_oc)

    if not final_text:
        final_text = "（agent 未返回回复，请稍后重试）"
    _add_thread_message(anchor_seq, repo_key, issue_id, agent_type, "agent", final_text, agent_type,
                        task_id=conv_task_id, generate_status=2 if conv_task_id else None)
    yield ("done", {"reply": final_text, "messages": _list_thread(anchor_seq)})


@router.get("/{seq}/thread", operation_id="events_thread", summary="Event conversation thread", description="Returns the event conversation thread messages.")
def get_event_thread(seq: int, user: dict = Depends(require_no_session_token)):
    evt = _load_event(seq)
    from src.domains.mgmt.knowledge import read_knowledge, _issue_num_from
    issue_num = _issue_num_from(evt["issue_id"])
    return {
        "seq": seq,
        "repo_key": evt["repo_key"],
        "issue_id": evt["issue_id"],
        "agent_type": evt["agent_type"],
        "gate": _thread_gate(evt["repo_key"], evt["issue_id"]),
        "messages": _list_thread(seq),
        "knowledge": read_knowledge(evt["repo_key"], agent_type=evt["agent_type"], issue_num=issue_num),
    }


@router.delete("/{seq}/chat", operation_id="events_chat_delete", summary="Delete event conversation thread", description="Clears the event conversation thread records.")
@audited
def delete_event_thread(seq: int, user: dict = Depends(require_no_session_token)):
    evt = _load_event(seq)
    from src.domains.mgmt.public import _check_repo_member
    _check_repo_member(user, evt["repo_key"])
    from src.kernel.session_manager import db_lock
    db = _rt_db
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM event_thread WHERE anchor_seq=?", (seq,))
        db.commit()
    return {"ok": True, "message": "对话已清理"}


@router.delete("/{seq}/knowledge/{scope}", operation_id="events_knowledge_delete", summary="Delete issue knowledge", description="Deletes agent knowledge produced for the event (file + DB + refs).")
@audited
def delete_event_knowledge(seq: int, scope: str, user: dict = Depends(require_no_session_token)):
    evt = _load_event(seq)
    if scope not in ("project", "issue", "issue_agent"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "scope 必须为 project/issue/issue_agent"})
    from src.domains.mgmt.public import _check_repo_member
    _check_repo_member(user, evt["repo_key"])

    from src.domains.mgmt.knowledge import knowledge_path, _issue_num_from
    import os

    issue_num = _issue_num_from(evt["issue_id"])
    agent_type = evt["agent_type"]
    _ag = agent_type if scope == "issue_agent" else ""
    _in = issue_num if scope != "project" else 0

    if scope != "project" and _in == 0:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "该事件无关联 Issue，无法删除 issue/issue_agent 级知识"})

    file_path = knowledge_path(evt["repo_key"], scope, agent_type=_ag, issue_num=_in)
    if os.path.isfile(file_path):
        os.remove(file_path)

    try:
        from src.domains.runtime.storage import get_storage
        storage = get_storage()
        if storage is not None:
            from src.domains.mgmt import public as _mgmt_public_obs
            for obs_key in _mgmt_public_obs.knowledge_obs_keys_scoped(
                    evt["repo_key"], scope, _ag, _in):
                storage.delete_object(obs_key)
    except Exception:
        pass

    from src.kernel.domain_read import mgmt_lib as _mgmt_lib_kdel
    _mg_kdel = _mgmt_lib_kdel(foreign_only=True)
    if _mg_kdel is not None:
        try:
            from src.kernel import cross_write as _xw_kdel
            _res_kdel = _xw_kdel.submit(
                "mgmt", "knowledge_event_delete",
                _xw_kdel.unique_key(f"knowledge-event-delete:{evt['repo_key']}:{scope}:{_ag}:{_in}"),
                {"repo_key": evt["repo_key"], "scope": scope, "agent_type": _ag,
                 "issue_num": native_issue_number(_in)},
                lambda: _mg_kdel.delete_event_knowledge(evt["repo_key"], scope, _ag, native_issue_number(_in)))
            if _res_kdel.get("status") == "failed":
                log.warning(f"event knowledge delete queued for retry: {_res_kdel.get('error')}")
            return {"ok": True, "scope": scope, "message": "知识已删除"}
        except Exception as _e_kdel:
            log.warning(f"event knowledge delete via lib failed, fallback to owner primitives: {_e_kdel}")
    from src.domains.mgmt import public as _mgmt_public_kdel
    _mgmt_public_kdel.delete_event_knowledge_any(evt["repo_key"], scope, _ag, _in)

    return {"ok": True, "scope": scope, "message": "知识已删除"}


@router.post("/{seq}/chat", operation_id="events_chat_send", summary="Send event conversation", description="Sends a message into the event conversation (non-streaming).")
@audited
async def send_conversation(seq: int, body: ConversationMessage, user: dict = Depends(require_no_session_token)):
    evt = _load_event(seq)
    gate = _thread_gate(evt["repo_key"], evt["issue_id"])
    if not gate["open"]:
        raise HTTPException(status_code=409, detail={"code": 409, "message": gate["reason"] or "该 Issue 流程已结束，评论已关闭"})
    if not (body.message or "").strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "消息不能为空"})
    final = {"reply": "", "messages": []}
    async for evt_type, data in _run_conversation(evt, body.message.strip(), user.get("username") or ""):
        if evt_type == "done":
            final = data
    return final


@router.post("/{seq}/chat/stream", operation_id="events_chat_stream", summary="Event conversation SSE", description="SSE streaming conversation. Direct mode streams live; queue mode returns a single done.")
@audited
async def stream_conversation(seq: int, body: ConversationMessage, user: dict = Depends(require_no_session_token)):
    from fastapi.responses import StreamingResponse
    evt = _load_event(seq)
    gate = _thread_gate(evt["repo_key"], evt["issue_id"])
    if not gate["open"]:
        raise HTTPException(status_code=409, detail={"code": 409, "message": gate["reason"] or "该 Issue 流程已结束，评论已关闭"})
    if not (body.message or "").strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "消息不能为空"})
    username = user.get("username") or ""

    async def event_stream():
        import json as _json
        async for evt_type, data in _run_conversation(evt, body.message.strip(), username):
            if evt_type == "thinking":
                yield f"data: {_json.dumps({'type': 'thinking', 'text': data})}\n\n"
            elif evt_type == "text":
                yield f"data: {_json.dumps({'type': 'text', 'text': data})}\n\n"
            elif evt_type == "done":
                yield f"data: {_json.dumps({'type': 'done', 'reply': data['reply'], 'messages': data['messages']})}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "Connection": "keep-alive"})


import threading as _conv_threading
import time as _conv_time
import uuid as _conv_uuid

_conv_tasks: dict = {}
_conv_tasks_lock = _conv_threading.RLock()

_conv_active: dict = {}
_conv_queues: dict = {}
_CONV_DB_RUNNING_STALE_SEC = _conv_env_float("CONVERSATION_DB_RUNNING_STALE_SEC", 600.0)
_CONV_HEARTBEAT_INTERVAL_SEC = _conv_env_float("CONVERSATION_HEARTBEAT_INTERVAL_SEC", 12.0)
_CONV_STREAM_TIMEOUT_SEC = _conv_env_float("CONVERSATION_STREAM_TIMEOUT_SEC", 300.0)

def _cleanup_conv_tasks():
    with _conv_tasks_lock:
        now = _conv_time.time()
        expired = [tid for tid, t in _conv_tasks.items()
                   if t.get("finished_at") and now - t["finished_at"] > 1800]
        for tid in expired:
            _conv_tasks.pop(tid, None)
            for _seq, _q in list(_conv_queues.items()):
                if tid in _q:
                    _q.remove(tid)


def _conv_register_task(seq: int, task_id: str):
    with _conv_tasks_lock:
        active = _conv_active.get(seq)
        active_task = _conv_tasks.get(active) if active else None
        if active_task and active_task.get("status") not in ("done", "error"):
            q = _conv_queues.setdefault(seq, [])
            if task_id not in q:
                q.append(task_id)
            return False, len(q)
        _conv_active[seq] = task_id
        return True, 0


def _conv_finish_task(seq: int, task_id: str):
    with _conv_tasks_lock:
        q = _conv_queues.get(seq)
        if q and task_id in q:
            q.remove(task_id)
        if _conv_active.get(seq) != task_id:
            return None
        _conv_active.pop(seq, None)
        while q:
            nid = q.pop(0)
            t = _conv_tasks.get(nid)
            if t and t.get("status") not in ("done", "error"):
                _conv_active[seq] = nid
                return nid
        _conv_queues.pop(seq, None)
        return None


def _conv_queue_position(seq: int, task_id: str) -> int:
    with _conv_tasks_lock:
        q = _conv_queues.get(seq) or []
        try:
            return q.index(task_id) + 1
        except ValueError:
            return 0


def _conv_start_next_task(seq: int, task_id: str, loop):
    if loop is None:
        return
    nxt = _conv_finish_task(seq, task_id)
    if not nxt:
        return
    with _conv_tasks_lock:
        t = _conv_tasks.get(nxt)
        if t:
            t["status"] = "running"
    try:
        loop.run_in_executor(None, _execute_conv_task, nxt, loop)
    except Exception as _e:
        log.warning(f"Event dialogue: start queued task {nxt} failed: {_e}")


def _conv_elapsed_seconds(created_at, finished_at=None, now=None) -> int:
    now = now if now is not None else _conv_time.time()
    if isinstance(created_at, (int, float)):
        end = finished_at if finished_at else now
        return max(0, int(end - created_at))
    if not created_at:
        return 0
    try:
        from datetime import datetime, timezone
        normalized = normalize_event_time(created_at)
        dt = datetime.fromisoformat(str(normalized).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0, int(now - dt.timestamp()))
    except Exception:
        return 0


@router.post("/{seq}/chat/submit", operation_id="events_chat_submit", summary="Submit event conversation (async)", description="Submits a conversation query and immediately returns a task_id; the agent executes in the background.")
@audited
async def submit_conversation(seq: int, body: ConversationMessage, user: dict = Depends(require_no_session_token)):
    _capture_plugin_main_loop()
    _cleanup_conv_tasks()
    evt = _load_event(seq)
    gate = _thread_gate(evt["repo_key"], evt["issue_id"])
    if not gate["open"]:
        raise HTTPException(status_code=409, detail={"code": 409, "message": gate["reason"] or "该 Issue 流程已结束，评论已关闭"})
    if not (body.message or "").strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "消息不能为空"})

    conv_task_id = "conv_" + _conv_uuid.uuid4().hex[:12]
    username = user.get("username") or ""

    _add_thread_message(seq, evt["repo_key"], evt["issue_id"], evt["agent_type"],
                        "user", body.message.strip(), username,
                        task_id=conv_task_id, generate_status=1)

    with _conv_tasks_lock:
        _conv_tasks[conv_task_id] = {
            "status": "queued", "events": [], "result": "", "error": "",
            "seq": seq, "repo_key": evt["repo_key"], "agent_type": evt["agent_type"],
            "issue_id": evt["issue_id"], "username": username,
            "message": body.message.strip(),
            "created_at": _conv_time.time(), "finished_at": 0,
        }

    should_start, position = _conv_register_task(seq, conv_task_id)
    loop = asyncio.get_running_loop()
    if not should_start:
        return {"task_id": conv_task_id, "seq": seq, "status": "queued",
                "queue_position": position}

    with _conv_tasks_lock:
        t = _conv_tasks.get(conv_task_id)
        if t:
            t["status"] = "running"
    loop.run_in_executor(None, _execute_conv_task, conv_task_id, loop)

    return {"task_id": conv_task_id, "seq": seq, "status": "running",
            "queue_position": 0}


def _execute_conv_task(task_id: str, loop):
    import json as _json
    _worker_final_text = ""
    injected_ids = []
    _conv_failed = False
    with _conv_tasks_lock:
        task = _conv_tasks.get(task_id)
        if not task:
            return
        task["status"] = "running"
        seq = task["seq"]
        repo_key = task["repo_key"]
        agent_type = task["agent_type"]
        issue_id = task["issue_id"]
        username = task["username"]
        message = task["message"]

    _mu = None
    try:
        evt = _load_event(seq)
        try:
            from src.kernel.session_manager import db_lock as _sdbl
            _sdb = _rt_db
            from datetime import datetime, timezone
            with _sdbl:
                c = _sdb.cursor()
                c.execute(
                    "UPDATE devops_agent_session SET last_active_at=?, status='active' "
                    "WHERE repo_key=? AND agent_type=?",
                    (datetime.now(timezone.utc).isoformat(), repo_key, agent_type),
                )
                _sdb.commit()
        except Exception as _swallow_e:
            log.warning(f"_execute_conv_task: swallowed exception: {_swallow_e}")
            _record_swallowed("events._execute_conv_task")
        from src.domains.runtime.agents.executor import stream_devops_agent
        _worker_final_text = ""
        repo_key = evt["repo_key"]
        agent_type = evt["agent_type"]
        issue_id = evt["issue_id"]
        anchor_seq = evt["seq"]
        from src.kernel.config import WORKSPACE_DIR
        from src.kernel.repo_key import from_repo_key
        from src.domains.mgmt.knowledge import _issue_num_from
        from src.domains.runtime.pipeline.event_pipeline import get_agent_workdir
        from src.kernel.prompt_builder import build_conversation_prompt
        from src.api.session_store import get_or_create_issue_session
        issue_num = _issue_num_from(issue_id)
        issue_sess_id = ""
        oc_session_id = ""
        if issue_num:
            isess = get_or_create_issue_session(repo_key, agent_type, f"#{issue_num}")
            issue_sess_id = isess.get("id") or ""
            oc_session_id = isess.get("runtime_session_id") or ""
        if not oc_session_id:
            from src.kernel.session_manager import db_lock as _sdbl
            _sdb = _rt_db
            with _sdbl:
                c = _sdb.cursor()
                c.execute("SELECT runtime_session_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?", (repo_key, agent_type))
                row = c.fetchone()
            oc_session_id = row[0] or "" if row else ""
        ws = get_agent_workdir(repo_key, agent_type, issue_id)
        import os
        os.makedirs(ws, exist_ok=True)
        prompt, injected_ids = build_conversation_prompt(evt, message, _list_thread(anchor_seq), agent_type, issue_num)
        from src.kernel.repo_key import from_repo_key
        from src.kernel.repo import Repo
        bot_token = Repo(repo_key).bot_token
        repository = from_repo_key(repo_key)
        from src.domains.runtime.pipeline.event_pipeline import resolve_actor_account
        account = resolve_actor_account(evt, repo_key)
        _worker_final_text = ""
        _conv_error_detail = ""
        from src.domains.insight.public import master_usage_for_task as _master_for_task
        _mu = _master_for_task(task_id, "hermes", cwd=ws, session_id=oc_session_id,
                               seq=anchor_seq, repo_key=repo_key, agent_type=agent_type)
        _mu.start()
        for evt_type, data in stream_devops_agent(
            prompt, cwd=ws, session_id=oc_session_id, event_type="event_dialogue",
            backend_name="hermes", account=account, bot_token=bot_token,
            agent_name="Event Dialogue Agent",
            agent_label=f"[event-conv|repo:{repo_key}|seq:{anchor_seq}]",
        ):
            _mu.feed(evt_type, data)
            if evt_type == "text" or evt_type == "token":
                t = data if isinstance(data, str) else str(data)
                _worker_final_text += t
                loop.call_soon_threadsafe(_push_conv_event, task_id, "text", t)
            elif evt_type == "done" or evt_type == "complete":
                if isinstance(data, dict):
                    _worker_final_text = data.get("text", "") or _worker_final_text
                    _d_errs = data.get("errors") or []
                    _d_stderr = data.get("stderr") or ""
                    if _d_errs:
                        _conv_error_detail = " ".join(str(e) for e in _d_errs) + " " + str(_d_stderr)
                    elif _d_stderr:
                        _conv_error_detail = str(_d_stderr)
                elif data:
                    _worker_final_text = data if isinstance(data, str) else str(data)
                break
            elif evt_type == "error":
                _conv_error_detail = str(data)[:500]
                _conv_failed = True
                if not _worker_final_text:
                    _worker_final_text = f"（对话执行失败：{str(data)[:500]}）"
                loop.call_soon_threadsafe(_push_conv_event, task_id, "error", str(data)[:500])
                break
    except Exception as e:
        _conv_failed = True
        _worker_final_text = f"（对话执行失败：{e}）"
        _conv_error_detail = str(e)[:500]
        loop.call_soon_threadsafe(_push_conv_event, task_id, "error", _worker_final_text)

    try:
        if repo_key and _conv_error_detail:
            _err_lower = _conv_error_detail.lower()
            _is_401 = is_auth_401_error(_err_lower)
            if _is_401:
                try:
                    from src.kernel.token_service import detect_and_mark_expired
                    _conv_error_code = detect_and_mark_expired(repo_key) or ""
                    if _conv_error_code:
                        log.warning(f"Event dialogue: token expired (error_code={_conv_error_code}), repo={repo_key}")
                except Exception as _ve:
                    log.warning(f"Event dialogue: 401 detect failed: {_ve}")
        if not _worker_final_text:
            _conv_failed = True
            _worker_final_text = "（无返回内容）"
        _conv_reason = (_conv_error_detail or "").strip() or ("无返回内容" if _conv_failed else "")
        if _conv_failed:
            _add_thread_message(seq, repo_key, issue_id, agent_type, "agent", _worker_final_text, agent_type,
                                task_id=task_id, generate_status=3)
        else:
            _add_thread_message(seq, repo_key, issue_id, agent_type, "agent", _worker_final_text, agent_type,
                                task_id=task_id, generate_status=2)

        if injected_ids:
            _add_thread_message(seq, repo_key, issue_id, agent_type, "system",
                                f"📌 本次注入知识：{', '.join(str(i) for i in injected_ids)}")

        with _conv_tasks_lock:
            t = _conv_tasks.get(task_id)
            if t:
                t["status"] = "error" if _conv_failed else "done"
                t["result"] = _worker_final_text
                t["error"] = _conv_reason
                t["finished_at"] = _conv_time.time()
                if not _conv_failed:
                    t["events"].append({"type": "done", "data": _worker_final_text})
        try:
            from src.kernel.session_manager import db_lock as _sdbl
            _sdb = _rt_db
            with _sdbl:
                c = _sdb.cursor()
                c.execute(
                    "UPDATE devops_agent_session SET status='idle' "
                    "WHERE repo_key=? AND agent_type=?",
                    (repo_key, agent_type),
                )
                _sdb.commit()
        except Exception as _swallow_e:
            log.warning(f"_execute_conv_task: swallowed exception: {_swallow_e}")
            _record_swallowed("events._execute_conv_task")
        if not _conv_failed:
            loop.call_soon_threadsafe(_push_conv_event, task_id, "done", _worker_final_text)
        if _mu is not None:
            _mu.finish(session_id=oc_session_id)
    finally:
        _conv_start_next_task(seq, task_id, loop)


def _push_conv_event(task_id: str, evt_type: str, data):
    with _conv_tasks_lock:
        t = _conv_tasks.get(task_id)
        if t:
            t["events"].append({"type": evt_type, "data": data})
            if evt_type == "text":
                t["result"] = (t.get("result", "") or "") + (data if isinstance(data, str) else str(data))


@router.get("/chat/task/{task_id}/status", operation_id="events_chat_task_status", summary="Event conversation async status", description="Queries conversation task status (memory first, DB fallback).")
def conv_task_status(task_id: str, user: dict = Depends(require_no_session_token)):
    with _conv_tasks_lock:
        task = _conv_tasks.get(task_id)
        if task:
            created = task.get("created_at") or 0
            finished = task.get("finished_at") or 0
            status = task["status"]
            payload = {
                "task_id": task_id, "status": status,
                "result": task.get("result", ""), "seq": task.get("seq", 0),
                "created_at": created, "elapsed": _conv_elapsed_seconds(created, finished),
                "reason": task.get("error", ""),
            }
            if status == "queued":
                payload["queue_position"] = _conv_queue_position(task.get("seq", 0), task_id)
            return payload

    from src.kernel.session_manager import db_lock
    db = _rt_db
    with db_lock:
        c = db.cursor()
        c.execute("SELECT role, generate_status, content, created_at FROM event_thread WHERE task_id=? ORDER BY id", (task_id,))
        rows = c.fetchall()
    has_user = any(r[0] == "user" for r in rows)
    has_agent = any(r[0] == "agent" for r in rows)
    created_at = rows[0][3] if rows else ""
    if has_agent:
        for r in rows:
            if r[0] == "agent":
                gen = r[1]
                ok = gen == 2
                return {"task_id": task_id, "status": "done" if ok else "error",
                        "result": r[2] or "", "reason": "" if ok else (r[2] or ""),
                        "created_at": created_at,
                        "elapsed": _conv_elapsed_seconds(created_at)}
    if has_user and not has_agent:
        elapsed = _conv_elapsed_seconds(created_at)
        if elapsed < _CONV_DB_RUNNING_STALE_SEC:
            return {"task_id": task_id, "status": "running", "result": "",
                    "created_at": created_at, "elapsed": elapsed}
        return {"task_id": task_id, "status": "error",
                "result": "", "error": "查询已中断（服务重启），请重新发送消息",
                "reason": "查询已中断（服务重启），请重新发送消息",
                "created_at": created_at, "elapsed": elapsed}
    return {"task_id": task_id, "status": "not_found"}


@router.get("/chat/task/{task_id}/stream", operation_id="events_chat_task_stream", summary="Event conversation async stream", description="Subscribes to conversation task SSE output (buffered replay + live append).")
async def conv_task_stream(task_id: str, user: dict = Depends(require_no_session_token)):
    from fastapi.responses import StreamingResponse

    async def event_stream():
        import json as _json
        import time as _wt
        sent = 0
        last_yield = _wt.time()

        def _sse(obj):
            return f"data: {_json.dumps(obj)}\n\n"

        def _db_lookup():
            from src.kernel.session_manager import db_lock
            with db_lock:
                c = _rt_db.cursor()
                c.execute("SELECT role, generate_status, content, created_at FROM event_thread WHERE task_id=? ORDER BY id", (task_id,))
                rows = c.fetchall()
            user_row = next((r for r in rows if r[0] == "user"), None)
            agent_row = next((r for r in rows if r[0] == "agent"), None)
            return user_row, agent_row

        with _conv_tasks_lock:
            task = _conv_tasks.get(task_id)
            events = list(task["events"]) if task else []
        for evt in events:
            yield _sse({"type": evt["type"], "text": evt["data"]})
            sent += 1
            last_yield = _wt.time()

        with _conv_tasks_lock:
            task = _conv_tasks.get(task_id)
            if task and task["status"] in ("done", "error"):
                return
            missing = task is None
        if missing:
            user_row, agent_row = _db_lookup()
            if agent_row:
                gen = agent_row[1]
                if gen == 2:
                    yield _sse({"type": "done", "text": agent_row[2] or ""})
                else:
                    yield _sse({"type": "error", "text": agent_row[2] or "对话执行失败"})
                return
            if not user_row:
                yield _sse({"type": "error", "text": "任务不存在"})
                return
        timeout = _wt.time() + _CONV_STREAM_TIMEOUT_SEC
        heartbeat_interval = _CONV_HEARTBEAT_INTERVAL_SEC
        while _wt.time() < timeout:
            await asyncio.sleep(0.5)
            with _conv_tasks_lock:
                task = _conv_tasks.get(task_id)
                if not task:
                    new_events = []
                    done = False
                else:
                    new_events = task["events"][sent:]
                    sent = len(task["events"])
                    done = task["status"] in ("done", "error")
            for evt in new_events:
                yield _sse({"type": evt["type"], "text": evt["data"]})
                last_yield = _wt.time()
            if done:
                break
            if not task:
                user_row, agent_row = _db_lookup()
                if agent_row:
                    if agent_row[1] == 2:
                        yield _sse({"type": "done", "text": agent_row[2] or ""})
                    else:
                        yield _sse({"type": "error", "text": agent_row[2] or "对话执行失败"})
                    break
                if not user_row:
                    yield _sse({"type": "error", "text": "任务不存在"})
                    break
                if _conv_elapsed_seconds(user_row[3]) >= _CONV_DB_RUNNING_STALE_SEC:
                    yield _sse({"type": "error", "text": "查询已中断（服务重启），请重新发送消息"})
                    break
            if _wt.time() - last_yield >= heartbeat_interval:
                yield ": keepalive\n\n"
                last_yield = _wt.time()

    return StreamingResponse(event_stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "Connection": "keep-alive",
                                      "X-Accel-Buffering": "no"})


@router.post("/{seq}/knowledge")
@audited
def add_knowledge(seq: int, body: KnowledgeBody, request: Request):
    evt = _load_event(seq)
    _require_event_bot_token(request, evt["repo_key"])
    if body.scope not in ("project", "issue", "issue_agent"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "scope 必须为 project/issue/issue_agent"})
    if not (body.content or "").strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "content 必填"})
    from src.domains.mgmt.public import max_content_bytes, format_content_limit, content_limit_config_hint
    _mcb = max_content_bytes()
    if len((body.content or "").encode("utf-8")) > _mcb:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"content 不能超过 {format_content_limit(_mcb)}{content_limit_config_hint()}"})
    from src.domains.mgmt.knowledge import write_knowledge, _issue_num_from
    issue_num = _issue_num_from(evt["issue_id"])
    task_id = write_knowledge(repo_key=evt["repo_key"], scope=body.scope, content=body.content,
                         status=body.status or "accepted", agent_type=evt["agent_type"],
                         issue_num=issue_num, source_seq=seq, created_by="agent")
    if task_id:
        _add_thread_message(seq, evt["repo_key"], evt["issue_id"], evt["agent_type"], "system",
                            f"📌 已提交 {body.scope} 级知识沉淀任务：{body.content}")
    return {"ok": True, "scope": body.scope, "task_id": task_id}


@router.post("/{seq}/flow/reset")
@audited
def flow_reset(seq: int, body: FlowResetBody, request: Request):
    evt = _load_event(seq)
    _require_event_bot_token(request, evt["repo_key"])
    issue_id = evt["issue_id"]
    if not issue_id:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "事件无关联 Issue，无法流程回退"})
    from src.api.session_store import get_issue_stage
    from src.domains.runtime.issues_center import set_issue_stage_with_pending_review_notify as set_issue_stage_with_notify
    allowed = {"vod": 0, "issue": 1, "coding": 2, "qa": 3, "sre": 4, "done": 5}
    to_stage = body.to_stage or "vod"
    if to_stage not in allowed:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"非法阶段: {to_stage}"})
    cur = (get_issue_stage(evt["repo_key"], issue_id) or {}).get("stage") or "vod"
    if allowed.get(to_stage, 0) >= allowed.get(cur, 0):
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"只能回退到更早阶段（当前 {cur}）"})
    cancelled = _cancel_issue_tasks(evt["repo_key"], issue_id)
    set_issue_stage_with_notify(evt["repo_key"], issue_id, to_stage, evt["agent_type"])
    _add_thread_message(seq, evt["repo_key"], issue_id, evt["agent_type"], "system",
                        f"🔄 流程干预：回退到 {to_stage} 阶段，取消 {cancelled} 个任务")
    return {"ok": True, "stage": to_stage, "cancelled": cancelled}


@router.get("/{owner}/{repo}", operation_id="events_list", summary="List repository events", description="Paged event list for a repository with optional filters. `issue` accepts `n`/`#n`/`##n` (normalized to `#n`, exact match on events.issue_id; legacy bare-numeric rows matched too); it uses the SAME scope as the issues views: rows with `entity_type='pull_request'` are excluded, so the count equals `issues detail.events_count` / `issues events.total` (PR-linked events stay visible without the filter or via `#pr_<n>`); `#pr_<n>` is passed through as-is; empty or `#0` yields an empty result. `issue_number` (Issue #6027) is an accepted alias of `issue` with identical normalization/scope (matching the `issues` group naming); pass either, or both only when they normalize to the same target (else 400). `seq` is an exact match on the live events table `seq` (0/1 hit, ANDed with the effective issue filter); COUNT uses the same filter as the list. Responses carry `seq_scope=live`: `seq` is this deployment's global monotonic events-table sequence and is NOT guaranteed identical across deployments/environments; archive pipeline segments use a separate sequence domain (tagged `seq_source=archive`).")
def list_events(owner: str, repo: str,
                      page: int = Query(1, ge=1),
                      page_size: int = Query(20, ge=1, le=100),
                      status: str = Query("", pattern="^(pending|running|completed|failed)?$"),
                      issue: Annotated[str | None, Query(description="Filter by issue: `n`/`#n`/`##n` normalized to `#n`; same scope as the issues views (excludes entity_type='pull_request'); `#pr_<n>` passthrough; empty or `#0` returns an empty result")] = None,
                      issue_number: Annotated[str | None, Query(description="Issue #6027: alias of `issue` (same normalization/scope), aligning the `events` group with the `issues` group naming. Pass either `issue` or `issue_number`; passing both with different normalized targets returns 400.")] = None,
                      seq: Annotated[int | None, Query(ge=1, description="Exact match on the live events table `seq` (this deployment's global monotonic sequence; archive pipelines use a separate domain). 0/1 hit; ANDed with the effective issue filter (`issue` or `issue_number`) when both are given; page offset is ignored")] = None,
                      engine_type: Annotated[str | None, Query(description="Issue #6537: filter by engine type (descriptor canonical, e.g. atomcode/codearts/codearts-acp; display aliases such as aishell accepted). Matches the event's executing engine from agent_tasks.runtime_id → agent_runtimes.name; events with no recorded engine (historical) are excluded. Issue #6831: this filter uses the task-level anchor only, so it is narrower than the row's fallback attribution (scene/session/instance-name); a row may display an engine_type that this filter would not select.")] = None,
                      runtime_id: Annotated[int | None, Query(ge=1, description="Issue #6537: filter by executing engine runtime_id (agent_tasks.runtime_id of the event's latest tasked run). ANDed with the other filters. Issue #6831: same task-level anchor as engine_type, narrower than the row's fallback attribution.")] = None,
                      user: dict = Depends(get_current_user_or_api_key)):
    from src.kernel.repo_key import to_repo_key, repo_key_candidates_ci, same_repo_key
    repo_key = to_repo_key(f"{owner}/{repo}")
    _cand = set(repo_key_candidates_ci(f"{owner}/{repo}"))

    _enforce_repo_session_read_scope(user, _cand)
    from src.api.deps import guard_repo_read
    guard_repo_read(user, "repo.pipeline.read", repo_key)

    from src.kernel.session_manager import db_lock

    db = _rt_db
    _owner_repo = f"{owner}/{repo}"
    _repo_keys = sorted(_cand)
    _rk_placeholders = ",".join("?" * len(_repo_keys))

    if issue is not None and issue_number is not None:
        if canonical_issue_ref(issue) != canonical_issue_ref(issue_number):
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "issue 与 issue_number 冲突：两者归一后不一致"})
    if issue is None:
        issue = issue_number

    where_clauses = [f"e.repo_key IN ({_rk_placeholders})"]
    params = list(_repo_keys)
    if status:
        where_clauses.append("e.status=?")
        params.append(status)
    if issue is not None:
        _issue_ids = issue_id_candidates(issue)
        if not _issue_ids or canonical_issue_ref(issue) == "#0":
            return {"events": [], "total": 0, "page": page, "page_size": page_size, "seq_scope": "live"}
        where_clauses.append(f"e.issue_id IN ({','.join('?' * len(_issue_ids))})")
        params.extend(_issue_ids)
        if not is_pr_subscription_ref(issue):
            where_clauses.append("COALESCE(e.entity_type,'')!='pull_request'")
    if seq is not None:
        where_clauses.append("e.seq=?")
        params.append(seq)

    _rt_id_sub = ("(SELECT t.runtime_id FROM agent_tasks t WHERE t.event_seq=e.seq "
                  "AND t.repo_key=e.repo_key "
                  "AND (e.agent_type IS NULL OR e.agent_type='' OR t.agent_type=e.agent_type) "
                  "AND t.runtime_id IS NOT NULL AND t.runtime_id>0 "
                  "ORDER BY t.created_at DESC, t.id DESC LIMIT 1)")
    if runtime_id is not None:
        where_clauses.append(f"{_rt_id_sub}=?")
        params.append(runtime_id)
    if engine_type:
        from src.domains.runtime.event_store import engine_type_query_names, escape_like_literal
        _et_names = engine_type_query_names(engine_type)
        if not _et_names:
            return {"events": [], "total": 0, "page": page, "page_size": page_size, "seq_scope": "live"}
        _et_match = " OR ".join("(ar.name=? OR ar.name LIKE ? ESCAPE '|')" for _ in _et_names)
        where_clauses.append(
            f"EXISTS (SELECT 1 FROM agent_runtimes ar WHERE ar.id={_rt_id_sub} AND ({_et_match}))")
        for _n in _et_names:
            params.extend([_n, f"{escape_like_literal(_n)}:%"])

    where_sql = " AND ".join(where_clauses)

    with runtime_read(_rt_db) as c:
        try:
            c.execute(f"SELECT COUNT(*) FROM events e WHERE {where_sql}", params)
            total = c.fetchone()[0]

            offset = 0 if seq is not None else (page - 1) * page_size
            c.execute(
                f"SELECT e.seq, e.event_type, e.agent_type, e.title, e.summary, e.status, e.created_at, "
                f"e.completed_at, "
                f"e.result, e.issue_id, "
                f"(SELECT t.id FROM agent_tasks t WHERE t.event_seq=e.seq ORDER BY t.created_at DESC, t.id DESC LIMIT 1) AS task_id, "
                f"CASE WHEN e.event_type IN ('a2a_event','cross_scene_handoff') "
                f"THEN e.payload ELSE NULL END AS a2a_payload, "
                f"e.repo_key, e.runtime, e.scene_id "
                f"FROM events e WHERE {where_sql} ORDER BY e.seq DESC LIMIT ? OFFSET ?",
                params + [page_size, offset]
            )
            from src.domains.runtime.a2a_event_identity import read_a2a_identity
            _cols = {d[0]: i for i, d in enumerate(c.description or [])}
            _rows = [{name: row[i] for name, i in _cols.items()} for row in c.fetchall()]
            _attrib = EventEngineAttribution(
                c, [{"seq": r["seq"], "repo_key": r["repo_key"] or "",
                     "agent_type": r["agent_type"] or "", "runtime": r["runtime"] or "",
                     "scene_id": r["scene_id"] or ""} for r in _rows])
            events = []
            for r in _rows:
                _p = {}
                _source_agent, _target_agent = "", ""
                if r["event_type"] in ("a2a_event", "cross_scene_handoff"):
                    try:
                        _p = json.loads(r["a2a_payload"] or "{}")
                    except Exception:
                        _p = {}
                    _source_agent, _target_agent = read_a2a_identity(_p, r["agent_type"])
                _att = _attrib.resolve(r["seq"])
                events.append(
                    {"seq": r["seq"], "event_type": r["event_type"],
                     "agent_type": r["agent_type"] or "",
                     "title": resolve_event_title(r["event_type"], r["title"]),
                     "summary": r["summary"] or resolve_event_title(r["event_type"], r["title"]),
                     "status": r["status"], "created_at": normalize_event_time(r["created_at"]),
                     "completed_at": normalize_event_time(r["completed_at"] or ""),
                     "result": r["result"] or "", "issue_id": r["issue_id"] or "",
                     "task_id": r["task_id"] or "",
                     "runtime_id": _att.get("runtime_id"), "engine_type": _att.get("engine_type", ""),
                     "source_agent": _source_agent, "target_agent": _target_agent})
        except Exception:
            return {"events": [], "total": 0, "page": page, "page_size": page_size, "seq_scope": "live"}

    return {"events": events, "total": total, "page": page, "page_size": page_size, "seq_scope": "live"}


ops_router = APIRouter(prefix="/api/events", tags=["events"])

_EVENTS_OPS_ENDPOINTS = [
    ("post", "/{seq}/terminate", "terminate_event", dict(
        operation_id="events_terminate", summary="Terminate event",
        description="Forcefully terminates a running event task. Worker mode cancels the task (cancelled); direct mode fail_task + cancels the subprocess. The event is marked failed.")),
    ("post", "/{seq}/redispatch", "redispatch_event", dict(
        operation_id="events_redispatch", summary="Redispatch event",
        description="Manually redispatches an event task (for tasks stuck running>10min or failed). Non-terminal tasks are requeued; terminal/missing tasks are marked failed and re-enqueued. local_only forces the original runtime.")),
    ("post", "/{seq}/a2a-redo", "a2a_redo_event", dict(
        operation_id="events_a2a_redo", summary="A2A redo (manual handoff)",
        description="Manually re-sends a downstream A2A handoff for a completed event whose agent did not actually hand off. Does NOT touch the original event/task (unlike redispatch); simply creates a new a2a_event via the standard A2A path.")),
    ("delete", "/{seq}/chat", "delete_event_thread", dict(
        operation_id="events_chat_delete", summary="Delete event conversation thread",
        description="Clears the event conversation thread records.")),
    ("delete", "/{seq}/knowledge/{scope}", "delete_event_knowledge", dict(
        operation_id="events_knowledge_delete", summary="Delete issue knowledge",
        description="Deletes agent knowledge produced for the event (file + DB + refs).")),
    ("post", "/{seq}/chat", "send_conversation", dict(
        operation_id="events_chat_send", summary="Send event conversation",
        description="Sends a message into the event conversation (non-streaming).")),
    ("post", "/{seq}/chat/stream", "stream_conversation", dict(
        operation_id="events_chat_stream", summary="Event conversation SSE",
        description="SSE streaming conversation. Direct mode streams live; queue mode returns a single done.")),
    ("post", "/{seq}/chat/submit", "submit_conversation", dict(
        operation_id="events_chat_submit", summary="Submit event conversation (async)",
        description="Submits a conversation query and immediately returns a task_id; the agent executes in the background.")),
    ("post", "/{seq}/knowledge", "add_knowledge", {}),
    ("post", "/{seq}/flow/reset", "flow_reset", {}),
]


def _register_ops_routes() -> None:
    import src.domains.runtime.routes.events as _self
    for method, path, func_name, kwargs in _EVENTS_OPS_ENDPOINTS:
        fn = getattr(_self, func_name, None)
        if fn is None:
            continue
        decorator = getattr(ops_router, method)
        decorator(path, **kwargs)(fn)


_register_ops_routes()


add_subgroup_routes(router)
add_subgroup_routes(ops_router)
