import uuid, json
from datetime import datetime
from src.kernel.session_manager import db, db_lock
from src.domains.runtime import public as rt
from src.domains.mgmt import public as mgmt
from src.kernel.baseline_naming import is_local_baseline_sentinel
from src.kernel.config import log
from src.kernel.time_utils import normalize_event_time


def get_agent_type_enable(agent_type: str) -> int:
    try:
        row = rt.read_one_any("agent_type_enable", (agent_type,))
        if row and row[0] is not None:
            return int(row[0])
    except Exception:
        pass
    return 1


def _session_row_read(repo_key: str, agent_type: str):
    try:
        return rt.read_one_any("devops_agent_session_row", (repo_key, agent_type))
    except Exception:
        try:
            row = rt.read_one_any("devops_agent_session_row_legacy", (repo_key, agent_type))
            return tuple(row) + ("",) if row is not None else None
        except Exception:
            return None


def is_agent_enabled(repo_key: str, agent_type: str) -> bool:
    try:
        row = _session_row_read(repo_key, agent_type)
        if row and row[4] is not None:
            return bool(int(row[4]))
    except Exception:
        pass
    return bool(get_agent_type_enable(agent_type))



def get_issue_stage(repo_key: str, issue_id: str) -> dict | None:
    from src.domains.runtime.issue_query import get_issue_stage as _impl
    return _impl(repo_key, issue_id)


def get_issue_stage_read(repo_key: str, issue_id: str) -> tuple[dict | None, bool]:
    return _get_issue_stage_impl(repo_key, issue_id)


def _get_issue_stage_impl(repo_key: str, issue_id: str) -> tuple[dict | None, bool]:
    _num = _issue_num_or_ident(issue_id)
    _read_ok = False
    if _num:
        try:
            from src.kernel.gsb.provider import get_service as _get_service
            _card = _get_service("runtime").get_issue_card(repo_key, _num)
            _read_ok = True
            if _card:
                return _card, False
        except Exception as _ge:
            log.warning(
                "session_store.get_issue_stage: provider failed, fallback to _any: "
                f"repo_key={repo_key} issue_id={issue_id!r} ident={_num!r}: {_ge}"
            )
        try:
            row = rt.read_one_any("issue_card_row", (repo_key, _num))
            _read_ok = True
            if row:
                return {"id": None, "stage": row[0], "owner_agent": row[1],
                        "a2a_seq": row[2], "updated_at": row[3], "assignee": row[4] or "",
                        "scene_id": row[5] or "",
                        "scene_user_id": row[6] or 0,
                        "parent_issue_id": row[7] or "",
                        "is_subtask_mode": row[8] or 0,
                        "allow_scene_override": row[9] or 0}, False
        except Exception as _fe:
            log.warning(
                "session_store.get_issue_stage: card fallback read failed: "
                f"repo_key={repo_key} issue_id={issue_id!r} ident={_num!r}: {_fe}"
            )
    elif str(issue_id or "").strip():
        from src.kernel.gsb.issue_card_metrics import observe_invalid_ident
        _provider = observe_invalid_ident(repo_key)
        log.debug(
            "session_store.get_issue_stage: ident not usable as card key, skip provider: "
            f"repo_key={repo_key} issue_id={issue_id!r} provider={_provider}"
        )
        _read_ok = True
    try:
        row = rt.read_one_any("issue_state_legacy_row", (repo_key, issue_id))
        if row:
            return {"id": row[0], "stage": row[1], "owner_agent": row[2],
                    "a2a_seq": row[3], "updated_at": row[4], "assignee": row[5] or "",
                    "scene_id": row[6] or "",
                    "scene_user_id": row[7] or 0,
                    "parent_issue_id": row[8] or "",
                    "is_subtask_mode": row[9] or 0,
                    "allow_scene_override": row[10] or 0}, False
    except Exception:
        pass
    return None, (bool(_num) and not _read_ok)


def _sync_issue_fields(repo_key: str, issue_id: str, fields: dict, touch_updated_at: bool = True,
                       ensure_row: bool = False, assignee: str = ""):
    _num = _issue_num_or_ident(issue_id)
    if not _num:
        return
    if not fields:
        return
    try:
        if ensure_row:
            _assignee = assignee or (fields.get("assignee") or "")
            from src.kernel.repo_key import um_column_for_repo
            _col = um_column_for_repo(repo_key) if _assignee else "gitcode_user"
            rt.ensure_issue_card(repo_key, _num, _assignee, _col)
        rt.update_issue_card_fields(repo_key, _num, dict(fields),
                                    touch_updated_at=touch_updated_at)
    except Exception as e:
        from src.kernel.config import log as _log2
        _log2.warning(f"sync issue table failed for {repo_key} #{_num}: {e}")


def set_issue_stage(repo_key: str, issue_id: str, stage: str, owner_agent: str,
                    a2a_seq: int | None = None, assignee: str = ""):
    if stage == "done":
        _num_guard = _issue_num_or_ident(issue_id)
        _current_status = ""
        if _num_guard:
            try:
                _row = rt.read_one_any("issue_status_by_repo_number", (repo_key, _num_guard))
                _current_status = str((_row[0] if _row else "") or "").strip()
            except Exception as _e:
                log.warning(f"set_issue_stage: read status failed {repo_key}/{issue_id}: {_e}")
        if _current_status not in ("completed", "cancelled"):
            log.warning(f"set_issue_stage: refuse stage=done for {repo_key}/{issue_id}: "
                        f"status={_current_status or 'empty'} not terminal")
            return False
    _fields = {"stage": stage, "owner_agent": owner_agent, "a2a_seq": a2a_seq}
    if assignee:
        _fields["assignee"] = assignee
    _sync_issue_fields(repo_key, issue_id, _fields, ensure_row=True, assignee=assignee)
    log.info(f"IssueState: repo={repo_key} issue={issue_id} stage={stage} owner={owner_agent} assignee={assignee}")

    _STAGE_TO_TASK_STATUS = {
        "vod": "processing", "issue": "processing", "coding": "processing",
        "qa": "processing", "sre": "processing",
        "pending_review": "pending_review", "done": "completed",
    }
    _task_status = _STAGE_TO_TASK_STATUS.get(stage)
    if _task_status:
        try:
            _issue_num = _issue_num_or_ident(issue_id)
            rt.exec_any("issue_status_sync", (_task_status, repo_key, _issue_num))
        except Exception as _e:
            log.warning(f"set_issue_stage: sync task.status failed: {_e}")
    return True


def set_issue_status_and_stage(repo_key: str, issue_id: str, status: str | None = None,
                               stage: str | None = None, owner_agent: str = "",
                               completed_reason: str | None = None,
                               clear_completed: bool = False,
                               require_status: str | None = None, c=None) -> int:
    _num = _issue_num_or_ident(issue_id)
    if not _num or (status is None and stage is None):
        return 0
    _clear = 1 if clear_completed else 0
    _st = status or ""
    _name = "issue_status_stage_write_guarded" if require_status else "issue_status_stage_write"
    _params = [status, stage, owner_agent or "", _clear, _st, _clear, _st,
               completed_reason, completed_reason, repo_key, _num]
    if require_status:
        _params.append(require_status)
    try:
        if c is not None:
            _cur = c.execute(rt.named_query_sql(_name), tuple(_params))
            _n = int(getattr(_cur, "rowcount", 0) or 0)
        else:
            _n = rt.exec_any(_name, tuple(_params))
    except Exception as _e:
        log.warning(f"set_issue_status_and_stage failed {repo_key}/#{_num}: {_e}")
        raise
    log.info(f"IssueState: repo={repo_key} issue={issue_id} status={status} "
             f"stage={stage} owner={owner_agent or '(keep)'} rows={_n}")
    return _n


def get_issue_owner(repo_key: str, issue_id: str) -> str:
    st = get_issue_stage(repo_key, issue_id)
    return st["owner_agent"] if st else "vod"


def get_issue_stage_name(repo_key: str, issue_id: str) -> str:
    st = get_issue_stage(repo_key, issue_id)
    return st["stage"] if st else "vod"


def get_issue_assignee(repo_key: str, issue_id: str) -> str:
    st = get_issue_stage(repo_key, issue_id)
    return (st["assignee"] if st else "") or ""


def sync_issue_assignee(repo_key: str, issue_id: str, assignee: str) -> bool:
    _asg = str(assignee or "").strip()
    _num = _issue_num_or_ident(issue_id)
    if not _asg or not _num:
        return False
    try:
        _st = get_issue_stage(repo_key, issue_id) or {}
        if (_st.get("assignee") or "").strip():
            return False
        return bool(rt.update_issue_card_fields(repo_key, _num, {"assignee": _asg},
                                                touch_updated_at=False))
    except Exception as e:
        from src.kernel.config import log as _log
        _log.warning(f"sync_issue_assignee failed for {repo_key} #{_num}: {e}")
        return False


def _scene_uid_or_zero(value):
    raw = str(value or "").strip()
    return 0 if raw.lower() in ("", "0", "none", "null") else value


def get_issue_scene(repo_key: str, issue_id: str) -> tuple:
    from src.domains.runtime.issue_query import get_issue_scene as _impl
    return _impl(repo_key, issue_id)


def get_issue_bound_scene(repo_key: str, issue_id: str) -> tuple:
    import re as _re
    _m = _re.match(r"^#?pr_\d+_(.+)$", str(issue_id or ""))
    if _m:
        return _m.group(1), 0
    st = get_issue_stage(repo_key, issue_id)
    if st and st.get("scene_id"):
        return st["scene_id"], _scene_uid_or_zero(st.get("scene_user_id", 0))
    _num = _issue_num_or_ident(issue_id)
    if _num:
        try:
            r = rt.read_one_any("issue_card_row", (repo_key, _num))
            if r and r[5]:
                return r[5], _scene_uid_or_zero(r[6])
        except Exception:
            pass
    return "", 0


def set_issue_skip_terminal_sre(repo_key: str, issue_id: str, skip: bool) -> None:
    rt.set_issue_skip_terminal_sre(repo_key, issue_id, bool(skip))


def get_issue_skip_terminal_sre(repo_key: str, issue_id: str) -> bool:
    try:
        return bool(rt.get_issue_skip_terminal_sre(repo_key, issue_id))
    except Exception as e:
        log.warning(f"get_issue_skip_terminal_sre failed repo={repo_key} issue={issue_id}: {e}")
        return False


def set_issue_scene(repo_key: str, issue_id: str, scene_id: str,
                    scene_user_id: "int | str | None" = None):
    _fields: dict = {"scene_id": scene_id or ""}
    if scene_user_id is not None:
        _fields["scene_user_id"] = scene_user_id
    _sync_issue_fields(repo_key, issue_id, _fields, ensure_row=True)
    from src.kernel.config import log
    _uid_desc = "preserve" if scene_user_id is None else scene_user_id
    log.info(f"IssueScene: repo={repo_key} issue={issue_id} scene={scene_id} uid={_uid_desc}")


def get_carried_context(repo_key: str, issue_number: int) -> dict:
    import json as _json
    _num = _issue_num_or_ident(issue_number)
    if not _num:
        return {}
    try:
        row = rt.read_one_any("issue_card_row", (repo_key, _num))
        if row and row[10]:
            _cc = row[10]
            return _json.loads(_cc) if isinstance(_cc, str) else (_cc or {})
    except Exception:
        pass
    return {}


def set_operator_scene_name(repo_key: str, issue_id: str, scene_name: str) -> None:
    _name = str(scene_name or "").strip()
    if not _name:
        return
    import json as _json
    _cc = get_carried_context(repo_key, _issue_num_or_ident(issue_id)) or {}
    if not isinstance(_cc, dict):
        _cc = {}
    _cc["operator_scene_name"] = _name
    _sync_issue_fields(repo_key, issue_id,
                       {"carried_context": _json.dumps(_cc, ensure_ascii=False)})
    log.info(f"OperatorSceneName: repo={repo_key} issue={issue_id} name={_name}")


def set_scene_override_flag(repo_key: str, issue_id: str, allowed: bool):
    val = 1 if allowed else 0
    _sync_issue_fields(repo_key, issue_id, {"allow_scene_override": val}, ensure_row=True)
    log.info(f"SceneOverride: repo={repo_key} issue={issue_id} allowed={val}")


def get_scene_override_flag(repo_key: str, issue_id: str) -> bool:
    _num = _issue_num_or_ident(issue_id)
    if _num:
        try:
            row = rt.read_one_any("issue_card_row", (repo_key, _num))
            return bool(row[9]) if row and row[9] else False
        except Exception:
            return False
    return False


def set_parent_issue(repo_key: str, issue_id: str, parent_issue_id: str):
    _sync_issue_fields(repo_key, issue_id, {"parent_issue_id": parent_issue_id or ""}, ensure_row=True)
    from src.kernel.config import log
    log.info(f"ParentIssue: repo={repo_key} issue={issue_id} parent={parent_issue_id}")


def get_parent_issue(repo_key: str, issue_id: str) -> str:
    st = get_issue_stage(repo_key, issue_id)
    return (st or {}).get("parent_issue_id", "")


def set_subtask_mode(repo_key: str, issue_id: str, enabled: bool = True):
    val = 1 if enabled else 0
    _sync_issue_fields(repo_key, issue_id, {"is_subtask_mode": val}, ensure_row=True)
    from src.kernel.config import log
    log.info(f"SubtaskMode: repo={repo_key} issue={issue_id} enabled={enabled}")


def is_subtask(repo_key: str, issue_id: str) -> bool:
    return bool(get_parent_issue(repo_key, issue_id))


def is_subtask_mode_enabled(repo_key: str, issue_id: str) -> bool:
    st = get_issue_stage(repo_key, issue_id)
    return bool((st or {}).get("is_subtask_mode", 0))


def get_subtask_issues(repo_key: str, parent_issue_id: str) -> list[dict]:
    _pid = parent_issue_id or ""
    if _pid and not str(_pid).startswith("#"):
        _pid = "#" + str(_pid)
    rows = rt.read_all_any("issue_children_by_parent", (repo_key, _pid))
    return [{"issue_id": "#" + str(r[0]), "stage": r[1], "owner_agent": r[2]} for r in rows]


def list_release_subissues(repo_key: str, parent_issue_number: int) -> list[dict]:
    _parent = _issue_num_or_ident(parent_issue_number)
    rows = rt.read_all_any("issue_release_children", (repo_key, _parent))
    out = []
    for r in rows:
        out.append({
            "issue_id": r[0],
            "sub_issue_number": r[1],
            "parent_issue_number": _parent,
            "title": r[2] or "",
            "status": r[3] or "active",
            "stage": r[4] or "vod",
            "candidate_sha": r[5] or "",
            "target_env": r[6] or "",
            "evidence_ref": r[7] or "",
            "result": r[8] or "",
            "failure_reason": r[9] or "",
            "approved_by": r[10] or 0,
            "approved_at": r[11] or "",
            "created_at": r[12] or "",
            "completed_at": r[13] or "",
        })
    return out


def _session_engine_uid_rt(runtime_id) -> str:
    try:
        rid = int(runtime_id or 0)
    except (TypeError, ValueError):
        rid = 0
    if not rid:
        return ""
    try:
        row = rt.read_one_any("agent_runtime_engine_uid_by_id", (rid,))
        return (row[0] or "") if row else ""
    except Exception:
        return ""


def get_or_create_agent_session(repo_key: str, agent_type: str,
                                 backend: str = "", runtime_id: int = 0,
                                 scene_id: str = "", user_id: int = 0) -> dict:
    row = None
    row = _session_row_read(repo_key, agent_type)

    if row:
        return {
            "id": row[0],
            "runtime_session_id": row[1] or "",
            "status": row[2] or "idle",
            "last_active_at": row[3] or "",
            "enable": bool(row[4]) if row[4] is not None else True,
            "engine_uid": (row[5] or "") if len(row) > 5 else "",
            "new": False,
            "repo_key": repo_key,
            "agent_type": agent_type,
        }

    sid = str(uuid.uuid4())
    now = datetime.now().isoformat()
    runtime_id = int(runtime_id or 0)
    if not runtime_id and backend:
        from src.domains.runtime.engine.engine_select import pick_engine
        from src.domains.runtime.engine.repo_dispatch_policy import (
            private_repo_loop_scene,
            repo_is_private,
        )
        _private_repo = bool(repo_key and repo_is_private(repo_key))
        _pick_scene, _pick_uid = scene_id, user_id
        _pick_scene_err = ""
        if _private_repo:
            if not _pick_scene:
                _pick_scene, _scene_uid, _pick_scene_err = private_repo_loop_scene(repo_key)
                if _pick_scene_err:
                    log.warning(
                        f"get_or_create_agent_session: private repo {repo_key} "
                        f"loop scene resolve failed agent={agent_type} "
                        f"reason_code={_pick_scene_err}")
                elif not _pick_uid:
                    _pick_uid = _scene_uid or 0
            if _pick_scene_err:
                runtime_id = 0
            else:
                runtime_id = pick_engine(repo_key, agent_type, fallback_runtime_id=0,
                                         scene_id=_pick_scene, user_id=_pick_uid) or 0
        else:
            runtime_id = pick_engine(repo_key, agent_type, fallback_runtime_id=0) or 0
        if not runtime_id and not _private_repo:
            from src.domains.mgmt.user.db import get_runtime_id_by_name, ensure_default_backend
            runtime_id = get_runtime_id_by_name(backend) or ensure_default_backend(backend) or 0
        elif not runtime_id and _private_repo:
            log.warning(f"get_or_create_agent_session: private repo {repo_key} "
                        f"agent={agent_type} has no authorized dedicated workagent, "
                        f"refuse public default engine fallback")
    _enable = get_agent_type_enable(agent_type)
    _sess_uid = _session_engine_uid_rt(runtime_id)
    _uid_written: list = []
    try:
        rt.ensure_agent_session(sid, repo_key, agent_type, runtime_id, status="idle",
                                enable=_enable, subscribe_events="[]", engine_uid=_sess_uid,
                                uid_written=_uid_written)
    except Exception as e:
        log.warning(f"Failed to create agent session: {e}")
        _ret_uid = _sess_uid if (_uid_written and _uid_written[0]) else ""
        return {"id": sid, "runtime_session_id": "", "status": "idle",
                "last_active_at": now, "enable": bool(_enable), "engine_uid": _ret_uid,
                "new": True, "repo_key": repo_key, "agent_type": agent_type}

    _ret_uid_ok = _sess_uid if (_uid_written and _uid_written[0]) else ""
    return {"id": sid, "runtime_session_id": "", "status": "idle",
            "last_active_at": now, "enable": bool(_enable), "engine_uid": _ret_uid_ok,
            "new": True, "repo_key": repo_key, "agent_type": agent_type}


def upsert_agent_session(*, repo_key: str, agent_type: str,
                         runtime_id: int = 0, skill: str = "", skill_id: int = 0,
                         repo_gitcode_token: str | None = None, status: str = "idle",
                         enable: int | None = None, subscribe_events: str | None = None) -> str:
    row = _session_row_read(repo_key, agent_type)
    if row:
        sid = row[0]
        fields: dict = {"runtime_id": runtime_id, "skill": skill, "skill_id": skill_id,
                        "status": status}
        if repo_gitcode_token is not None:
            fields["repo_gitcode_token"] = repo_gitcode_token
        if enable is not None:
            fields["enable"] = enable
        if subscribe_events is not None:
            fields["subscribe_events"] = subscribe_events
        _mirror_uid = _session_engine_uid_rt(runtime_id)
        if _mirror_uid:
            rt.update_agent_session_fields(
                sid, {k: v for k, v in fields.items()})
            try:
                rt.update_agent_session_fields(sid, {"engine_uid": _mirror_uid},
                                               touch_last_active=False)
            except Exception:
                pass
            return sid
        rt.update_agent_session_fields(sid, fields)
        return sid
    sid = str(uuid.uuid4())
    _enable = enable if enable is not None else get_agent_type_enable(agent_type)
    _sub = subscribe_events if subscribe_events is not None else "[]"
    rt.ensure_agent_session(sid, repo_key, agent_type, runtime_id, skill=skill,
                            skill_id=skill_id, repo_gitcode_token=repo_gitcode_token or "",
                            status=status, enable=_enable, subscribe_events=_sub,
                            engine_uid=_session_engine_uid_rt(runtime_id))
    return sid


def update_agent_session(session_id: str, status: str = "idle",
                         oc_session_id: str = None):
    try:
        fields: dict = {"status": status}
        if oc_session_id:
            fields["runtime_session_id"] = oc_session_id
        rt.update_agent_session_fields(session_id, fields)
    except Exception as e:
        log.warning(f"Failed to update session {session_id}: {e}")


def list_agent_sessions(repo_key: str) -> list[dict]:
    try:
        rows = rt.read_all_any("devops_agent_sessions_by_repo", (repo_key,))
        result = []
        for r in rows:
            backend_name = ""
            if r[2]:
                _brow = rt.read_one_any("agent_runtime_name_by_id", (r[2],))
                if _brow and _brow[0]:
                    backend_name = _brow[0]
            result.append({"id": r[0], "agent_type": r[1], "backend": backend_name,
                           "runtime_session_id": r[3] or "", "status": r[4],
                           "last_active_at": normalize_event_time(r[5] or ""),
                           "enable": bool(r[6]) if r[6] is not None else True})
        return result
    except Exception:
        return []


def delete_agent_session(repo_key: str, agent_type: str) -> bool:
    try:
        return rt.delete_agent_sessions(repo_key, agent_type) > 0
    except Exception:
        return False


def ensure_default_agent_sessions(repo_key: str):
    try:
        _scene_count = mgmt.count_active_scenes_any(repo_key)
        if _scene_count == 0:
            from src.domains.mgmt.pipeline_config import apply_market_scene_by_name
            apply_market_scene_by_name(repo_key, "default")
            log.info(f"ensure_default_agent_sessions: created default scene for {repo_key}")
    except Exception as _e:
        log.warning(f"ensure_default_agent_sessions: scene creation skipped: {_e}")

    import os
    _path = os.path.join(os.path.dirname(__file__), "..", "..", "configs", "agent-skill-mapping.json")
    if not os.path.exists(_path):
        log.warning(f"ensure_default_agent_sessions: {_path} not found, skip")
        return

    with open(_path, "r", encoding="utf-8") as _f:
        _cfg = json.load(_f)
    _mapping = _cfg.get("scenes", {}).get("default", {}).get("mapping", {})
    try:
        from src.domains.mgmt.user.db import get_repo_scene
        _scene_id = get_repo_scene(repo_key) or "default"
        _scene_mapping = _cfg.get("scenes", {}).get(_scene_id, {}).get("mapping", {})
        if _scene_mapping:
            _mapping = _scene_mapping
    except Exception:
        pass
    if not _mapping:
        return

    with db_lock:
        c = db.cursor()
        from src.domains.runtime.engine.engine_select import resolve_default_engine
        for _at, _sk in _mapping.items():
            try:
                from src.domains.mgmt.user.db import resolve_skill_id
                _skill_id = resolve_skill_id(_sk, repo_key=repo_key)
                _rid = resolve_default_engine(repo_key, _at) or 0
                upsert_agent_session(
                    repo_key=repo_key, agent_type=_at,
                    runtime_id=_rid, skill=_sk, skill_id=_skill_id,
                    repo_gitcode_token=None, status="idle",
                    enable=None, subscribe_events=None,
                )
            except Exception as e:
                log.warning(f"Failed to create session for {_at}: {e}")
        db.commit()

    log.info(f"Auto-created agent sessions for repo={repo_key} from default scene")


def remove_agent_sessions(repo_key: str) -> int:
    try:
        _cnt = rt.delete_agent_sessions(repo_key)
        if _cnt:
            log.info(f"Removed {_cnt} agent session(s) for repo={repo_key}")
        return _cnt
    except Exception as e:
        log.warning(f"Failed to remove sessions for {repo_key}: {e}")
        return 0



_ISSUE_SESSION_PR_SEP = "::pr"


def issue_session_key(issue_id: str, pr_number="") -> str:
    from src.kernel.pr_scope import normalize_pr_number
    base = issue_id or ""
    _pr = normalize_pr_number(pr_number)
    if not _pr or base.endswith(f"{_ISSUE_SESSION_PR_SEP}{_pr}"):
        return base
    return f"{base}{_ISSUE_SESSION_PR_SEP}{_pr}"


def split_issue_session_key(key: str) -> tuple[str, str]:
    from src.kernel.pr_scope import normalize_pr_number
    text = str(key or "")
    idx = text.rfind(_ISSUE_SESSION_PR_SEP)
    if idx < 0:
        return text, ""
    _pr = normalize_pr_number(text[idx + len(_ISSUE_SESSION_PR_SEP):])
    if not _pr:
        return text, ""
    return text[:idx], _pr


def get_or_create_issue_session(repo_key: str, agent_type: str, issue_id: str,
                                pr_number="") -> dict:
    issue_id = issue_session_key(issue_id, pr_number)
    row = None
    try:
        row = rt.read_one_any("issue_agent_session_row", (repo_key, agent_type, issue_id))
    except Exception:
        row = None
    if row:
        return {"id": row[0], "runtime_session_id": row[1] or "",
                "status": row[2] or "idle", "last_active_at": row[3] or "",
                "session_engine": row[4] or "", "new": False}

    _seed = ""
    sid = str(uuid.uuid4())
    now = datetime.now().isoformat()
    try:
        rt.exec_any("issue_agent_session_insert",
                    (sid, repo_key, agent_type, issue_id, _seed, "", "idle", now))
    except Exception as e:
        log.warning(f"Failed to create issue session: {e}")
        return {"id": sid, "runtime_session_id": _seed, "status": "idle",
                "last_active_at": now, "session_engine": "", "new": True}
    return {"id": sid, "runtime_session_id": _seed, "status": "idle",
            "last_active_at": now, "session_engine": "", "new": True}


def update_issue_session(session_id: str, runtime_session_id: str = None, status: str = None,
                         session_engine: str = None):
    if not session_id:
        return
    fields: dict = {}
    if runtime_session_id is not None:
        fields["runtime_session_id"] = runtime_session_id
    if session_engine is not None:
        fields["session_engine"] = session_engine
    if status is not None:
        fields["status"] = status
    if not fields:
        return
    try:
        rt.update_issue_agent_session_fields(session_id, fields)
    except Exception as e:
        log.warning(f"Failed to persist session {session_id}: {e}")


def get_issue_session(repo_key: str, agent_type: str, issue_id: str,
                      pr_number="") -> dict | None:
    issue_id = issue_session_key(issue_id, pr_number)
    row = rt.read_one_any("issue_agent_session_row", (repo_key, agent_type, issue_id))
    if not row:
        return None
    return {"id": row[0], "runtime_session_id": row[1] or "",
            "status": row[2] or "idle", "last_active_at": row[3] or "",
            "session_engine": row[4] or ""}


def guard_issue_session_pointer(isess: dict, current_engine: str) -> str:
    sid = (isess or {}).get("runtime_session_id") or ""
    if not sid:
        return ""
    ptr_engine = (isess or {}).get("session_engine") or ""
    if not ptr_engine or not current_engine:
        return sid
    if ptr_engine != current_engine:
        log.info(f"session engine guard: pointer engine '{ptr_engine}' != current '{current_engine}', "
                 f"drop cross-engine session pointer (sid={sid[:12]}...)")
        return ""
    return sid


def list_issue_sessions(repo_key: str, agent_type: str = "") -> list[dict]:
    try:
        if agent_type:
            rows = rt.read_all_any("issue_agent_sessions_by_repo_agent", (repo_key, agent_type))
        else:
            rows = rt.read_all_any("issue_agent_sessions_by_repo", (repo_key,))
    except Exception:
        return []
    out = []
    for r in rows:
        _issue_id, _pr = split_issue_session_key(r[3])
        out.append({"id": r[0], "repo_key": r[1], "agent_type": r[2],
                    "issue_id": _issue_id, "pr_number": _pr,
                    "runtime_session_id": r[4] or "", "status": r[5],
                    "last_active_at": normalize_event_time(r[6]),
                    "created_at": normalize_event_time(r[7])})
    return out


def remove_issue_sessions(repo_key: str):
    try:
        return rt.exec_any("issue_agent_session_delete_by_repo", (repo_key,))
    except Exception as e:
        log.warning(f"Failed to remove issue sessions for {repo_key}: {e}")
        return 0


TARGET_BRANCH_SOURCE_SCENE_WORK_BRANCH = "target_scene_work_branch"
TARGET_BRANCH_SOURCE_UNCONFIRMED_NO_SCENE_WORK_BRANCH = "unconfirmed_no_target_scene_work_branch"


def _issue_num_or_ident(issue_id) -> "int | str | None":
    from src.kernel.issue_ident import card_ident_number
    return card_ident_number(issue_id)


def _scene_binding_active(repo_key: str, scene_id: str) -> bool:
    if not scene_id:
        return False
    try:
        from src.domains.mgmt.pipeline_config import (
            scene_registration_status, scene_registration_is_active)
        _status = scene_registration_status(scene_id, repo_key)
    except Exception as _e:
        log.debug(f"_scene_binding_active: registration check skipped for {scene_id}: {_e}")
        return True
    return scene_registration_is_active(_status)


def resolve_scene_id(repo_key: str, issue_id: str = "") -> str:
    try:
        scene_id = (get_issue_scene(repo_key, issue_id)[0] or "")
    except Exception:
        return ""
    if not scene_id:
        return ""
    if _scene_binding_active(repo_key, scene_id):
        return scene_id
    try:
        from src.domains.mgmt.pipeline_config import resolve_registered_scene_id
        replacement = resolve_registered_scene_id(scene_id, repo_key)
    except Exception:
        replacement = ""
    if replacement:
        return replacement
    try:
        from src.domains.mgmt.user.db import get_repo_scene
        fallback = get_repo_scene(repo_key) or ""
    except Exception:
        fallback = ""
    if fallback and fallback != scene_id and _scene_binding_active(repo_key, fallback):
        return fallback
    return ""


def get_scene_advanced_options(repo_key: str, scene_id: str) -> dict:
    if not repo_key or not scene_id:
        return {}
    try:
        _raw = mgmt.pipeline_scene_advanced_options(scene_id, [repo_key])
        if not _raw:
            return {}
        opts = json.loads(_raw) if isinstance(_raw, str) else (_raw or {})
        return opts if isinstance(opts, dict) else {}
    except Exception:
        return {}


def get_scene_work_branch(repo_key: str, scene_id: str = "", issue_id: str = "") -> str:
    if not scene_id:
        scene_id = resolve_scene_id(repo_key, issue_id)
    if not scene_id:
        return ""
    raw = str(get_scene_advanced_options(repo_key, scene_id).get("work_branch", "") or "").strip()
    if is_local_baseline_sentinel(raw):
        log.warning(f"get_scene_work_branch: local baseline sentinel '{raw}' ignored "
                    f"(repo={repo_key} scene={scene_id}); fallback to runtime real baseline")
        return ""
    return raw


def get_issue_status(repo_key: str, issue_id: str) -> str:
    _num = _issue_num_or_ident(issue_id)
    if _num is None:
        return ""
    try:
        row = rt.read_one_any("issue_card_row", (repo_key, _num))
        return (row[11] if row and row[11] else "") or ""
    except Exception as _e:
        from src.kernel.config import log as _log3
        _log3.warning(f"get_issue_status failed for {repo_key} #{_num}: {_e}")
        return ""


