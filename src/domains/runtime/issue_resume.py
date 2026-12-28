from __future__ import annotations

import json as _json
import urllib.request

from src.domains.runtime.event_store import get_events
from src.domains.mgmt.pipeline_config import get_pipeline_config
from src.api.session_store import get_issue_scene, set_issue_stage
from src.domains.runtime.engine.terminal_replay import replay_terminal_comments
from src.kernel.config import log
from src.kernel.owner_db import db_pair
from src.kernel.prompt_builder import format_base_url_candidates, resolve_a2a_base


def _event_seq_sort_key(event: dict) -> int:
    try:
        return int((event or {}).get("seq") or 0)
    except (TypeError, ValueError):
        return 0


def issue_resume_core(repo_key: str, issue_number, *, issue_id: int | None = None) -> dict:
    """把 cancelled/failed 需求恢复到 processing 并按最后完成节点的 next 续派。

    两个入口共用：HTTP ``POST /api/issues/{id}/resume``（经 ``to_thread``）与 Issue
    评论 ``/resume``/``恢复任务``（同步直调）。返回
    ``{"affected", "resume_stage", "dispatch", "replayed"}``：``affected`` 为条件
    UPDATE 命中行数，评论入口据此区分 ``user_resume`` 与 ``user_resume_noop``。

    ``issue_id`` 仅用于无 ``repo_key``/``issue_number`` 的历史单行（按主键恢复）。
    """
    db, db_lock = db_pair("runtime")
    affected = 0
    with db_lock:
        c = db.cursor()
        if repo_key and issue_number:
            # Issue #1741：同一 repo_key+issue_number 多行全量幂等恢复（只改状态，不插新卡）。
            # Issue #4238：failed 与 cancelled 同走恢复入口，恢复后回到 processing 并重派。
            c.execute(
                "UPDATE issue SET status='processing', completed_reason=NULL, completed_at=NULL "
                "WHERE repo_key=? AND issue_number=? AND status IN ('cancelled','failed')",
                (repo_key, issue_number))
        elif issue_id is not None:
            c.execute(
                "UPDATE issue SET status='processing', completed_reason=NULL, completed_at=NULL "
                "WHERE id=? AND status IN ('cancelled','failed')",
                (issue_id,))
        affected = int(c.rowcount or 0)
        db.commit()

    out = {"affected": affected, "resume_stage": "", "dispatch": "skipped", "replayed": 0}
    if not affected:
        log.info(f"Issue {repo_key}/#{issue_number} resume noop (not cancelled/failed)")
        return out

    _issue_id = f"#{issue_number}" if issue_number else ""
    if not _issue_id:
        return out

    _events = get_events(repo_key, issue_id=_issue_id, limit=50)
    _last_completed_agent = ""
    # get_events 按 seq 倒序返回（最新在前）；显式按 seq 倒序取最新完成节点，
    # 避免从最早事件推算 next 而把续派目标固定在 vod/旧节点。
    for _e in sorted(_events, key=lambda e: _event_seq_sort_key(e), reverse=True):
        if _e.get("status") == "completed" and _e.get("agent_type"):
            _last_completed_agent = _e["agent_type"]
            break

    _scene_tuple = get_issue_scene(repo_key, _issue_id)
    _scene_id = (_scene_tuple[0] if _scene_tuple and _scene_tuple[0] else "") or "default"
    _pipe_cfg = get_pipeline_config(_scene_id, repo_key=repo_key)
    _nodes = (_pipe_cfg or {}).get("nodes", [])
    _resume_stage = ""
    if _last_completed_agent:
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

    # 时序固定：定 stage → 落 stage → A2A 续派 → 补投，补投必须看到已定的 resume_stage。
    set_issue_stage(repo_key, _issue_id, _resume_stage, "resume")
    try:
        # Issue #1858：恢复续办走 A2A 控制面基址（含可选网关 /a2a 前缀）。
        _a2a_base = resolve_a2a_base()
        if not _a2a_base:
            raise RuntimeError("A2A base_url unresolved")
        _a2a_url = _a2a_base.rstrip("/") + "/api/a2a"
        _a2a_payload = _json.dumps({
            "agent": _resume_stage,
            "payload": {
                "repository": repo_key.replace("gitcode:", ""),
                "issue_number": issue_number,
                "context": f"resume from cancelled/failed, last_completed={_last_completed_agent}, next={_resume_stage}",
            }
        }).encode()
        _req = urllib.request.Request(
            _a2a_url,
            data=_a2a_payload,
            headers={"Content-Type": "application/json"},
            method="POST")
        with urllib.request.urlopen(_req, timeout=5):
            out["dispatch"] = "ok"
        log.info(f"Issue {repo_key}/#{issue_number} resumed → re-dispatched to stage={_resume_stage}")
    except Exception as _e:
        out["dispatch"] = "failed"
        try:
            _candidates = format_base_url_candidates("/api/a2a")
        except Exception:
            _candidates = ""
        log.warning(f"Issue {repo_key}/#{issue_number} resume re-dispatch failed: {_e}; {_candidates}")

    # Issue #5304：把终态期间收到的用户追补消息按 seq 去重补投给恢复目标 agent。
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
