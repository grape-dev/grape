from __future__ import annotations

import json as _json
import urllib.request

from src.domains.runtime import a2a_dispatch as _a2ad
from src.domains.runtime.awaiting_input import AWAITING_INPUT_STATUS
from src.domains.runtime.event_store import get_events
from src.domains.mgmt.pipeline_config import get_pipeline_config
from src.api.session_store import get_issue_scene, set_issue_stage
from src.domains.runtime.engine.terminal_replay import replay_terminal_comments
from src.kernel.config import log
from src.kernel.owner_db import db_pair
from src.kernel.prompt_builder import format_base_url_candidates, resolve_a2a_base
from src.api.pipeline_constants import NON_PIPELINE_EVENT_TYPES
from src.kernel.system_trace_events import SYSTEM_TRACE_EVENT_TYPES


RESUME_SOURCE_STATUSES = ("cancelled", "failed", AWAITING_INPUT_STATUS)


def issue_resume_core(repo_key: str, issue_number, *, issue_id: int | None = None,
                      resume_stage: str = "") -> dict:
    db, db_lock = db_pair("runtime")
    affected = 0
    _terminal_rows = []
    _status_sql = ",".join("?" for _ in RESUME_SOURCE_STATUSES)
    with db_lock:
        c = db.cursor()
        if repo_key and issue_number:
            c.execute(
                "SELECT id, status, completed_reason, completed_at FROM issue "
                f"WHERE repo_key=? AND issue_number=? AND status IN ({_status_sql})",
                (repo_key, issue_number) + RESUME_SOURCE_STATUSES)
            _terminal_rows = c.fetchall()
        elif issue_id is not None:
            c.execute(
                "SELECT id, status, completed_reason, completed_at FROM issue "
                f"WHERE id=? AND status IN ({_status_sql})",
                (issue_id,) + RESUME_SOURCE_STATUSES)
            _terminal_rows = c.fetchall()

    out = {"affected": affected, "resume_stage": "", "dispatch": "skipped", "replayed": 0,
           "error_status": None, "error_detail": None}
    if not _terminal_rows:
        log.info(f"Issue {repo_key}/#{issue_number} resume noop "
                 f"(not {'/'.join(RESUME_SOURCE_STATUSES)})")
        return out

    _issue_id = f"#{issue_number}" if issue_number else ""
    if not _issue_id:
        return out

    _events = get_events(repo_key, issue_id=_issue_id, limit=50)
    # 审计/元数据与系统留痕事件不是执行载体，不能顶替最后完成节点（Issue #7539）。
    _non_execution = set(NON_PIPELINE_EVENT_TYPES) | set(SYSTEM_TRACE_EVENT_TYPES)
    _last_completed_agent = ""
    for _e in reversed(_events):
        if str(_e.get("event_type") or "") in _non_execution:
            continue
        if _e.get("status") == "completed" and _e.get("agent_type"):
            _last_completed_agent = _e["agent_type"]
            break

    _scene_tuple = get_issue_scene(repo_key, _issue_id)
    _scene_id = (_scene_tuple[0] if _scene_tuple and _scene_tuple[0] else "") or "default"
    _pipe_cfg = get_pipeline_config(_scene_id, repo_key=repo_key)
    _nodes = (_pipe_cfg or {}).get("nodes", [])
    _resume_stage = ""
    _requested_stage = str(resume_stage or "").strip()
    if _requested_stage and any(_n.get("id") == _requested_stage for _n in _nodes):
        _resume_stage = _requested_stage
    if not _resume_stage and _last_completed_agent:
        for _n in _nodes:
            if _n.get("id") == _last_completed_agent:
                _resume_stage = _n.get("next", "")
                break
    if not _resume_stage:
        _resume_stage = _nodes[0].get("id", "vod") if _nodes else "vod"
    out["resume_stage"] = _resume_stage
    if not _resume_stage or _resume_stage == "done":
        log.info(f"Issue {repo_key}/#{issue_number} resume has no next stage "
                 f"(stage={_resume_stage or '-'}, last_completed={_last_completed_agent or '-'})")
        return out

    with db_lock:
        c = db.cursor()
        if repo_key and issue_number:
            c.execute(
                "UPDATE issue SET status='processing', completed_reason=NULL, completed_at=NULL "
                f"WHERE repo_key=? AND issue_number=? AND status IN ({_status_sql})",
                (repo_key, issue_number) + RESUME_SOURCE_STATUSES)
        else:
            c.execute(
                "UPDATE issue SET status='processing', completed_reason=NULL, completed_at=NULL "
                f"WHERE id=? AND status IN ({_status_sql})",
                (issue_id,) + RESUME_SOURCE_STATUSES)
        affected = int(c.rowcount or 0)
        db.commit()
    out["affected"] = affected
    if not affected:
        log.info(f"Issue {repo_key}/#{issue_number} resume noop (already resumed)")
        return out

    def _rollback_terminal_rows() -> None:
        if not _terminal_rows:
            return
        try:
            with db_lock:
                _rc = db.cursor()
                for _rid, _st, _cr, _ca in _terminal_rows:
                    _rc.execute(
                        "UPDATE issue SET status=?, completed_reason=?, completed_at=? WHERE id=?",
                        (_st, _cr, _ca, _rid))
                db.commit()
        except Exception as _rbe:
            log.warning(f"Issue {repo_key}/#{issue_number} rollback terminal rows failed: {_rbe}")

    _source = ""
    _candidate_base = ""
    try:
        _target = _a2ad.resolve_a2a_dispatch_target(0)
        _a2a_base = (_target.get("base") or "").rstrip("/")
        _source = _target.get("source") or ""
        _candidates = [cand.get("base_url") if isinstance(cand, dict) else cand
                       for cand in (_target.get("candidates") or [])]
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
        _bot_token = ""
        try:
            from src.domains.mgmt.public import get_repo_bot_token_no_global
            _bot_token = get_repo_bot_token_no_global(repo_key) or ""
        except Exception:
            pass
        _a2a_result = _a2ad.dispatch_a2a(
            _a2a_base,
            {"agent": _resume_stage,
             "payload": {
                 "repository": repo_key.replace("gitcode:", ""),
                 "issue_number": issue_number,
                 "context": f"resume from cancelled, "
                            f"last_completed={_last_completed_agent}, next={_resume_stage}",
             }},
            {"X-Bot-Token": _bot_token},
            _a2ad._dispatch_timeout_seconds(),
        )
        if _a2a_result.get("status") != "ok":
            _a2a_status = _a2a_result.get("status", "unknown")
            _rollback_terminal_rows()
            log.error(f"Issue {repo_key}/#{issue_number} resume re-dispatch failed "
                      f"(stage={_resume_stage}, source={_source}, "
                      f"base={_candidate_base or _a2a_base}): A2A 返回 {_a2a_status}")
            out["dispatch"] = "failed"
            out["error_status"] = 422
            out["error_detail"] = {
                "code": 422,
                "message": f"续办重派失败：A2A 重新交办未成功（{_a2a_status}）",
                "reason": f"A2A 返回 {_a2a_status}",
                "candidate_base_url": _candidate_base or _a2a_base,
                "source": _source, "upstream_status": 0,
                "upstream_body": str(_a2a_result)[:500]}
            return out
        out["dispatch"] = "ok"
        set_issue_stage(repo_key, _issue_id, _resume_stage, "resume")
        log.info(f"Issue {repo_key}/#{issue_number} resumed → re-dispatched to stage={_resume_stage}")
    except _a2ad.A2ADispatchError as _de:
        _code = _a2ad.classify_dispatch_http_status(_de)
        _detail = _de.as_detail(_code)
        if not _detail.get("candidate_base_url"):
            _detail["candidate_base_url"] = (_candidate_base or _de.base_url or "")
        if not _detail.get("source"):
            _detail["source"] = _source or _de.source or ""
        _rollback_terminal_rows()
        log.error(f"Issue {repo_key}/#{issue_number} resume re-dispatch failed "
                  f"(stage={_resume_stage}, source={_detail.get('source', '')}, "
                  f"base={_detail.get('candidate_base_url', '')}, "
                  f"upstream={_detail.get('upstream_status', 0)}): {_de}")
        if _code == 422:
            _detail.setdefault("hint", "续办派发通道不可用，请显式指定可用的 A2A "
                                       "base_url（--base-url）后重试")
        out["dispatch"] = "failed"
        out["error_status"] = _code
        out["error_detail"] = _detail
        return out
    except Exception as _e:
        _rollback_terminal_rows()
        _reason = f"续办重派派发异常（传输层）：{type(_e).__name__}: {str(_e)[:200]}"
        log.error(f"Issue {repo_key}/#{issue_number} resume re-dispatch exception "
                  f"(source={_source}): {_e}")
        out["dispatch"] = "failed"
        out["error_status"] = 502
        out["error_detail"] = {
            "code": 502, "message": _reason[:300], "reason": _reason,
            "candidate_base_url": _candidate_base, "source": _source,
            "upstream_status": 0}
        return out

    try:
        _replay = replay_terminal_comments(repo_key, _issue_id, _resume_stage, _scene_id)
        out["replayed"] = int(_replay.get("replayed") or 0)
        if _replay.get("replayed"):
            log.info(f"Issue {repo_key}/#{issue_number} resumed → replayed "
                     f"{_replay['replayed']} pending message(s) to {_resume_stage} "
                     f"seq={_replay.get('replay_seq')}")
    except Exception as _rpe:
        log.warning(f"Issue {repo_key}/#{issue_number} resume pending-message replay failed: {_rpe}")

    return out
