from src.kernel.audit.decorators import audited

import json
import asyncio

from fastapi import APIRouter, HTTPException, Depends, Query
from src.api.exception_handlers import INTERNAL_ERROR_MESSAGE

from pydantic import BaseModel

from src.domains.mgmt.user import db as user_db

from src.api.deps import get_current_user_or_api_key, get_bot_token, require_no_session_token

from src.kernel.agent_roles import ROLES, role_to_legacy
from src.kernel.config import log
from src.kernel.db_registry import DomainUnavailable

from src.domains.runtime import public as _rt_agents

from src.kernel.time_utils import normalize_event_time
from src.kernel.subgroup_routing import add_subgroup_routes

router = APIRouter(prefix="/api/agents", tags=["agents"])


AGENT_TYPES = [role_to_legacy(r) for r in ROLES]



def _raise_search_timeout(exc: Exception, scope: str = "events") -> None:
    detail = _rt_agents.search_timeout_detail(exc, scope)
    if detail:
        raise HTTPException(status_code=504, detail=detail) from exc

# Issue #4240：事件统计卡状态集合（单一来源，前端 AgentView EVENT_STATUSES 与之对齐）
EVENT_STATUSES = ("pending", "completed", "running", "failed", "cancelled")

def _update_scene_engine_ids(repo_key: str, agent_type: str, engine_ids: list[int], user_id: int = 0):
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.pipeline_config import _query_scene_by_id, update_custom_scene
    scene_id = ""
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT dev_scene FROM managed_repos WHERE repo_key=?", (repo_key,))
            row = c.fetchone()
            if row and row[0]:
                scene_id = row[0]
    except Exception:
        pass
    if not scene_id:
        return "", False
    scene_info = _query_scene_by_id(scene_id, repo_key=repo_key)
    if not scene_info:
        return "", False
    _uids = []
    try:
        from src.domains.mgmt.user.db import get_engine_uid_by_runtime_id
        _uids = [get_engine_uid_by_runtime_id(int(x)) for x in (engine_ids or [])]
    except (TypeError, ValueError):
        _uids = []
    _all_resolved = bool(engine_ids) and all(_uids)
    nodes = scene_info.get("nodes", [])
    existing_snapshot = [dict(n) for n in nodes if isinstance(n, dict)]
    updated = False
    had_selector = False
    for node in nodes:
        if (node.get("tag") or node.get("id", "")) == agent_type:
            _sel = node.get("engine_selector") or {}
            had_selector = bool(isinstance(_sel, dict) and _sel.get("tags"))
            if _all_resolved:
                node["engine_runtime_uids"] = [str(u).strip().lower() for u in _uids if u]
                node["engine_runtime_ids"] = []
            else:
                node["engine_runtime_ids"] = list(engine_ids or [])
                node["engine_runtime_uids"] = []
            node["engine_selector"] = {}
            updated = True
            break
    if updated:
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        _validate_scene_engine_ids(
            [node], repo_key, existing_nodes=existing_snapshot)
        update_custom_scene(
            scene_id=scene_id, repo_key=repo_key, nodes=nodes)
    return scene_id, had_selector

async def _remove_vod_bot(app_id: str) -> None:
    if not app_id:
        return
    try:
        from src.api.main import bot_manager
        if bot_manager and bot_manager.api:
            await bot_manager.remove_bot(app_id)
            log.info(f"VOD IM: removed bot {app_id[:30]} from BotManager (unbind)")
    except Exception as e:
        log.warning(f"VOD BotManager update failed: {e}")

def _unbind_vod_im(repo_key: str) -> tuple[str, str, bool]:
    from datetime import datetime, timezone
    from src.kernel.session_manager import db, db_lock
    row = _rt_agents.read_one_any("devops_session_vod_id", (repo_key,))
    if not row:
        return "", "", False
    session_id = row[0]
    inst = _active_repo_installation(repo_key)
    old_app_id = str((inst.get("config") or {}).get("app_id", "") or "")
    if not old_app_id:
        return "", session_id, False

    released = False
    try:
        from src.domains.runtime.public import im_db_connection
        conn = im_db_connection()
        try:
            released = int(conn.execute(
                "SELECT COUNT(*) FROM grape_t_channel_installation WHERE legacy_app_id=? "
                "  AND status='active' AND NOT (scope='repo' AND repo_key=?)",
                (old_app_id, repo_key)).fetchone()[0]) == 0
        finally:
            conn.close()
    except Exception as e:
        log.warning(f"VOD IM: install ref check failed: {e}")

    with db_lock:
        c = db.cursor()
        if released:
            c.execute("UPDATE unified_user_mapping SET feishu_open_id='', feishu_name='', app_id='', "
                      "updated_at=? WHERE app_id=?",
                      (datetime.now(timezone.utc).isoformat(), old_app_id))
        from src.kernel.domain_read import runtime_lib as _rt_lib_vd
        from src.kernel import cross_write as _xw_vd
        _vd_done = False
        _rt_vd = _rt_lib_vd(foreign_only=True)
        if _rt_vd is not None:
            _rt_vd_ok = _rt_vd
            _vd_done = _xw_vd.submit_if_lib(
                _rt_vd_ok, "runtime", "vod_conversations_delete",
                f"vod-conv-del:{session_id}", {"agent_session_ids": [str(session_id)]},
                lambda: _rt_vd_ok.delete_vod_conversations(agent_session_ids=[str(session_id)]), log)
        if not _vd_done:
            _rt_agents.vod_conversations_delete([session_id])
        db.commit()

    log.info(f"VOD IM: unbound app_id={old_app_id[:30]} repo={repo_key} (released={released})")
    try:
        from src.domains.runtime.public import revoke_installation
        if revoke_installation("repo", repo_key=repo_key, app_id=old_app_id):
            log.info(f"VOD IM: grape_t_channel_installation revoked for {repo_key}")
    except Exception as e:
        log.warning(f"VOD IM: revoke grape_t_channel_installation failed: {e}")
    return old_app_id, session_id, released

def _get_agent_type_meta(agent_type: str) -> dict | None:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            from src.kernel.domain_read import runtime_lib as _ru_lib_b07f0c_f
            _ru_lib_b07f0c = _ru_lib_b07f0c_f(foreign_only=True)
            if _ru_lib_b07f0c is not None:
                row = _ru_lib_b07f0c.read_one("agent_type_b07f0c", (agent_type,))
            else:
                row = _rt_agents.read_one_any("agent_type_row", (agent_type,))
            if row:
                return {"agent_type": row[0], "display_name": row[1], "description": row[2],
                        "default_backend": row[3] or "", "icon": row[4] or "", "order_num": row[5] or 0,
                        "enable": bool(row[6]) if row[6] is not None else True}
        except Exception as e:
            log.error(f"agent_type query failed for {agent_type}: {e}")
            raise HTTPException(status_code=500, detail={
                "code": 500, "error_code": "AGENT_TYPE_QUERY_FAILED",
                "message": f"agent_type 查询失败: {e}"})
    return None

@router.get("/types")
def list_agent_types():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            from src.kernel.domain_read import runtime_lib as _ru_lib_7eae90_f
            _ru_lib_7eae90 = _ru_lib_7eae90_f(foreign_only=True)
            if _ru_lib_7eae90 is not None:
                rows = _ru_lib_7eae90.read_all("agent_type_7eae90", ())
            else:
                rows = _rt_agents.read_all_any("agent_type_all")
        except Exception as e:
            log.error(f"agent_type list query failed: {e}")
            raise HTTPException(status_code=500, detail={
                "code": 500, "error_code": "AGENT_TYPE_LIST_FAILED",
                "message": f"agent_type 列表查询失败: {e}"})

    COLORS = {"vod": "var(--pk)", "issue": "var(--r)", "coding": "var(--a)", "qa": "var(--pu)", "sre": "var(--or)"}
    BGS = {"vod": "#fde8f0", "issue": "#fce5e5", "coding": "#e3edfd", "qa": "#f3e9fe", "sre": "#fef0e4"}

    return {"types": [{
        "agent_type": r[0], "display_name": r[1], "description": r[2] or "",
        "default_backend": r[3] or "", "icon": r[4] or "",
        "order_num": r[5] or 0,
        "enable": bool(r[6]) if r[6] is not None else True,
        "color": COLORS.get(r[0], "var(--t2)"),
        "bg": BGS.get(r[0], "var(--bg)"),
    } for r in rows]}

@router.get("/{name}/{owner}/{repo}", operation_id="agents_detail", summary="Get agent config", description="Returns the agent session config (runtime/skill/engine bindings) for name/owner/repo. metrics.total_events is the sum of the five whitelisted statuses (pending/completed/running/failed/cancelled, unknown statuses excluded); the unbounded raw count is returned separately as metrics.total_events_raw.")
def get_agent_detail(name: str, owner: str, repo: str, issue_number: str = "",
                     seq: int = Query(0, ge=0, description="目标事件序号，命中时返回 highlight_seq 并定位所在页"),
                     keyword: str = Query("", description="事件关键词搜索（seq/issue_id/event_type/title/summary/actor）"),
                     page: int = Query(1, ge=1, description="页码，从 1 开始"),
                     page_size: int = Query(10, ge=1, le=100, description="每页条数"),
                     user: dict = Depends(require_no_session_token)):
    if name not in AGENT_TYPES:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"未知 Agent: {name}"})

    meta = _get_agent_type_meta(name)
    if not meta:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"Agent 类型未配置: {name}"})

    from src.kernel.repo_key import to_repo_key
    _owner_repo = f"{owner}/{repo}"
    repo_key = to_repo_key(_owner_repo)

    from src.api.deps import check_repo_access
    check_repo_access(user, repo_key)

    from src.kernel.repo_key import repo_key_candidates
    _repo_keys = repo_key_candidates(_owner_repo)
    _rk_placeholders = ",".join("?" * len(_repo_keys))

    highlight_issue_id = ""
    if issue_number:
        _inum = str(issue_number).strip().lstrip("#")
        if _inum:
            highlight_issue_id = f"#{_inum}"

    highlight_seq = int(seq or 0)

    from src.kernel.session_manager import db, db_lock
    session_data = {}
    event_stats = {st: 0 for st in EVENT_STATUSES}
    total_events_raw = None
    recent_events = []
    events_total = 0
    vod_bot_connected = False
    vod_conversations = []
    _vod_app_id = ""

    from src.kernel.repo_key import parse_repo_key as _parse_rk_pre
    _provider_pre = "gitcode"
    if _repo_keys:
        _provider_pre, _, _ = _parse_rk_pre(_repo_keys[0])
    from src.domains.mgmt.vcs import create_provider as _create_provider_pre
    _token_col_pre = _create_provider_pre(_provider_pre).session_token_field()

    _gs_row_pre = None
    _gs_row_ok = False
    _gs_cnts_pre = None
    _gs_ev_pre = None
    _gs_svc_pre = None
    try:
        from src.kernel.gsb.provider import get_service as _gs_pre
        _gs_svc_pre = _gs_pre("runtime")
    except Exception as _ge_pre:
        log.debug(f"agents: gsb runtime service unavailable: {_ge_pre}")
    if highlight_seq > 0:
        _target_page = None
        _page_resolved = False
        if _gs_svc_pre is not None:
            try:
                _target_page = _gs_svc_pre.event_seq_page(
                    _repo_keys, name, highlight_seq, keyword=keyword, page_size=page_size)
                _page_resolved = True
            except Exception as _ge_pre:  # noqa: BLE001
                _raise_search_timeout(_ge_pre)
                log.debug(f"agents: provider event_seq_page failed, fallback: {_ge_pre}")
        if not _page_resolved:
            try:
                _target_page = _rt_agents.event_seq_page(
                    _repo_keys, name, highlight_seq, keyword=keyword, page_size=page_size)
            except Exception as _ge_pre:  # noqa: BLE001
                _raise_search_timeout(_ge_pre)
                raise
        if _target_page:
            page = _target_page

    if _gs_svc_pre is not None:
        try:
            _gs_row_pre = _gs_svc_pre.get_agent_session_row(_repo_keys, name, _token_col_pre)
            _gs_row_ok = True
        except Exception as _ge_pre:
            log.debug(f"agents: provider agent_session_row failed, fallback: {_ge_pre}")
        try:
            _gs_cnts_pre = _gs_svc_pre.get_event_status_counts(_repo_keys, name)
        except Exception as _ge_pre:
            log.debug(f"agents: provider event_status_counts failed, fallback: {_ge_pre}")
        try:
            _gs_ev_pre = _gs_svc_pre.search_events(
                _repo_keys, name, keyword=keyword, page=page, page_size=page_size)
        except Exception as _ge_pre:  # noqa: BLE001
            _raise_search_timeout(_ge_pre)
            log.debug(f"agents: provider search_events failed, fallback: {_ge_pre}")

    with db_lock:
        c = db.cursor()
        try:
            row = _gs_row_pre
            if not _gs_row_ok:
                row = _rt_agents.agent_session_row(_repo_keys, name, _token_col_pre)
            if row:
                backend_name = ""
                instance_name_val = ""
                if row[1]:
                    from src.kernel.domain_read import runtime_lib as _rt_lib_rn
                    _rn_lib = _rt_lib_rn(foreign_only=True)
                    if _rn_lib is not None:
                        brow = _rn_lib.read_one("runtime_name_cred", (row[1],))
                    else:
                        brow = _rt_agents.read_one_any("runtime_name_cred", (row[1],))
                    if brow and brow[0]:
                        backend_name = brow[0]
                        _dev = ""
                        if brow[1]:
                            _d = _rt_agents.read_one_any("credential_device_name", (brow[1],))
                            _dev = _d[0] if _d else ""
                        from src.domains.runtime.public import instance_name
                        instance_name_val = instance_name(brow[0], _dev or "", brow[1] or 0)
                _sub_evts = []
                try:
                    _sub_evts = json.loads(row[9] or "[]") if row[9] else []
                except Exception:
                    _sub_evts = []
                session_data = {"id": row[0], "runtime": backend_name, "skill": row[2] or "", "skill_id": row[3] or 0, "repo_token_exists": bool(row[4]), "runtime_session_id": row[5], "status": row[6], "last_active_at": row[7],
                               "instance_name": instance_name_val,
                               "runtime_id": row[1] or 0,
                               "enable": bool(row[8]) if row[8] is not None else True,
                               "subscribe_events": _sub_evts}
        except Exception:
            pass

        if name == "vod" and session_data.get("id"):
            try:
                _vod_rows = _rt_agents.read_all_any("vod_conv_rows_by_session",
                                                    (session_data["id"],))
                vod_conversations = [
                    {"chat_id": r[0], "chat_name": r[1] or "", "runtime_session_id": r[2] or "",
                     "status": r[3], "last_active_at": normalize_event_time(r[4] or "")}
                    for r in _vod_rows
                ]
            except Exception:
                pass
            _vod_inst = _active_repo_installation(repo_key)
            _vod_app_id = str((_vod_inst.get("config") or {}).get("app_id", "") or "")
            vod_bot_connected = bool(_vod_app_id)

        try:
            _cnts = _gs_cnts_pre
            if _cnts is None:
                _cnts = _rt_agents.event_status_counts(_repo_keys, name)
            _raw_total = 0
            for r in _cnts:
                if not r:
                    continue
                _cnt = int(r[1] or 0)
                _raw_total += _cnt
                if r[0] in event_stats:
                    event_stats[r[0]] = _cnt
            total_events_raw = _raw_total
        except Exception:
            pass

        _rows_ev: list = []
        try:
            _ev = _gs_ev_pre
            if _ev is not None:
                events_total = int(_ev.get("total") or 0)
                _rows_ev = list(_ev.get("rows") or [])
            else:
                events_total, _rows_ev = _rt_agents.events_search(
                    _repo_keys, name, keyword=keyword, page=page, page_size=page_size)
        except Exception as e:
            _raise_search_timeout(e)
            log.warning(f"agent events search failed (keyword={keyword!r}): {e}")
            events_total = 0
        try:
            recent_events = [
                {"seq": r[0], "event_type": r[1], "title": r[2] or r[1], "actor": r[3] or "",
                 "summary": r[4] or r[2] or r[1],
                 "status": r[5], "created_at": normalize_event_time(r[6]),
                 "backend": r[7] or "", "skill": r[8] or "",
                 "exit_code": r[9], "duration": r[10],
                 "started_at": normalize_event_time(r[11] or ""), "completed_at": normalize_event_time(r[12] or ""),
                 "issue_id": r[13] or "", "repo_key": r[14] or ""}
                for r in _rows_ev
            ]
        except Exception as e:
            log.warning(f"agent events search query failed (keyword={keyword!r}): {e}")

    try:
        _rt_agents.attach_event_trace_origins(recent_events)
    except ImportError:
        raise
    except DomainUnavailable as e:
        log.warning(f"agent events trace origins unavailable: {e}")
        raise
    except Exception as e:
        log.warning(f"agent events trace origins skipped: {e!r}")

    COLORS = {"vod": "var(--pk)", "issue": "var(--r)", "coding": "var(--a)", "qa": "var(--pu)", "sre": "var(--or)"}
    BGS = {"vod": "#fde8f0", "issue": "#fce5e5", "coding": "#e3edfd", "qa": "#f3e9fe", "sre": "#fef0e4"}

    skill_scope = ""
    if session_data.get("skill_id"):
        try:
            with db_lock:
                c = db.cursor()
                row = _rt_agents.read_one_any("skill_scope_by_id", (session_data["skill_id"],))
                skill_scope = row[0] if row else ""
        except Exception:
            pass

    pool = []
    _eids = []
    try:
        from src.domains.runtime.public import instance_name
        from src.domains.mgmt.pipeline_config import get_scene_engine_ids
        from src.kernel.session_manager import db, db_lock
        def _lookup_worker_name(_p):
            _cid = _p.get("credential_id") or 0
            _wname = ""
            try:
                with db_lock:
                    c = db.cursor()
                    if _cid:
                        from src.kernel.domain_read import runtime_lib as _ru_lib_f8ea2f_f
                        _ru_lib_f8ea2f = _ru_lib_f8ea2f_f(foreign_only=True)
                        if _ru_lib_f8ea2f is not None:
                            _wr = _ru_lib_f8ea2f.read_one("runtime_credentials_f8ea2f", (_cid,))
                        else:
                            _wr = _rt_agents.read_one_any("credential_name", (_cid,))
                        _wname = (_wr[0] or "") if _wr else ""
                    else:
                        from src.kernel.domain_read import runtime_lib as _rt_lib_wn
                        _wn_lib = _rt_lib_wn(foreign_only=True)
                        if _wn_lib is not None:
                            _wr = _wn_lib.read_one("runtime_host_name", (_p.get("runtime_id") or 0,))
                        else:
                            _wr = _rt_agents.read_one_any("runtime_host_name",
                                                         (_p.get("runtime_id") or 0,))
                        _wname = (_wr[0] or "") if _wr else ""
            except Exception:
                _wname = ""
            return _wname
        _scene_id = ""
        try:
            with db_lock:
                c.execute("SELECT dev_scene FROM managed_repos WHERE repo_key IN ({}) LIMIT 1".format(_rk_placeholders),
                          tuple(_repo_keys))
                _sr = c.fetchone()
            if _sr and _sr[0]:
                _scene_id = _sr[0]
        except Exception:
            pass
        _uid = user.get("id", 0) if isinstance(user, dict) else 0
        def _lookup_worker_name(_p):
            _cid = _p.get("credential_id") or 0
            _wname = ""
            try:
                if not _cid:
                    from src.kernel.domain_read import runtime_lib as _rt_lib_wn2
                    _wn2_lib = _rt_lib_wn2(foreign_only=True)
                    if _wn2_lib is not None:
                        _wr = _wn2_lib.read_one("runtime_host_name", (_p.get("runtime_id") or 0,))
                        _wname = (_wr[0] or "") if _wr else ""
                        return _wname
                _wr = (_rt_agents.read_one_any("credential_name", (_cid,)) if _cid
                       else _rt_agents.read_one_any("runtime_host_name",
                                                    (_p.get("runtime_id") or 0,)))
                _wname = (_wr[0] or "") if _wr else ""
            except Exception:
                _wname = ""
            return _wname

        _eids = get_scene_engine_ids(_scene_id, name, repo_key=repo_key, user_id=_uid)
        if _eids:
            from src.domains.runtime.public import _engines_by_ids, load_engine_selection, _norm_repo
            _cfg = load_engine_selection()
            _repo = _norm_repo(repo_key)
            pool = _engines_by_ids(_eids, _repo, _cfg)
            for _p in pool:
                _p["instance_name"] = instance_name(_p.get("name") or "engine", _p.get("device_name") or "", _p.get("credential_id") or 0)
                _p["worker_name"] = _lookup_worker_name(_p)
    except Exception:
        pass

    detached_engines = []
    detached_engines_degraded = False
    detached_engines_unavailable_reason = ""
    try:
        from src.kernel.session_manager import db as _sdb, db_lock as _slock
        with _slock:
            _sc = _sdb.cursor()
            _sc.execute("SELECT dev_scene FROM managed_repos WHERE repo_key IN ({})".format(_rk_placeholders),
                        tuple(_repo_keys))
            _r = _sc.fetchone()
            _dev_scene = _r[0] if _r else ""
        if _dev_scene:
            with _slock:
                _sc = _sdb.cursor()
                _sc.execute("SELECT id FROM devops_pipeline_scene WHERE scene_id=? AND repo_key IN ({}) LIMIT 1".format(_rk_placeholders),
                            (_dev_scene, *_repo_keys))
                _sr = _sc.fetchone()
            if _sr:
                from src.domains.runtime.public import get_detached_engine_hints
                _det = get_detached_engine_hints(scene_row_id=_sr[0])
                detached_engines = _det.get("hints") or []
                detached_engines_degraded = bool(_det.get("degraded"))
                detached_engines_unavailable_reason = _det.get("reason") or ""
    except Exception as _de:
        log.warning(f"get_agent_detail: detached_engines lookup failed: {_de}")
        detached_engines_degraded = True
        detached_engines_unavailable_reason = detached_engines_unavailable_reason or "query"

    return {
        "agent_type": name,
        "display_name": meta["display_name"],
        "icon": meta["icon"],
        "description": meta["description"],
        "color": COLORS.get(name, "var(--t2)"),
        "bg": BGS.get(name, "var(--bg)"),
        "backend": session_data.get("instance_name") or session_data.get("backend", ""),
        "backends": [p.get("instance_name") or p.get("name") for p in pool],
        "pool": pool,
        "declared_runtime_ids": _eids or [],
        "effective_runtime_id": session_data.get("runtime_id", 0),
        "detached_engines": detached_engines,
        "detached_engines_degraded": detached_engines_degraded,
        "detached_engines_unavailable_reason": detached_engines_unavailable_reason,
        "skill": session_data.get("skill", ""),
        "skill_id": session_data.get("skill_id", 0),
        "skill_scope": skill_scope,
        "repo_token_exists": bool(session_data.get("repo_token_exists", False)),
        "subscribe_events": session_data.get("subscribe_events", []),
        "status": session_data.get("status", "idle"),
        "last_active": session_data.get("last_active_at", ""),
        "metrics": {
            "total_events": sum(event_stats.values()),
            "total_events_raw": total_events_raw,
            "event_stats": event_stats,
        },
        "recent_events": recent_events,
        "events_total": events_total,
        "events_page": page,
        "events_page_size": page_size,
        "highlight_issue_id": highlight_issue_id,
        "highlight_seq": highlight_seq,
        "im": {
            "im_app_id": _vod_app_id,
            "connected": vod_bot_connected,
            "conversations": vod_conversations,
        } if name == "vod" else None,
    }

class AgentConfig(BaseModel):
    backend: str = ""
    backends: list[str] | None = None
    skill: str = ""
    skill_id: int = 0
    skill_scope: str = ""
    enable: bool | None = None
    subscribe_events: list | None = None
    im_app_id: str = ""
    im_app_secret: str = ""
    im_unbind: bool = False

@router.post("/{name}/{owner}/{repo}/clean", operation_id="agents_clean", summary="Clean agent session", description="Cleans an agent session by clearing runtime_session_id; a new session is created on the next event.")
@audited
def clean_agent_session(name: str, owner: str, repo: str,
                              user: dict = Depends(require_no_session_token)):
    if name not in AGENT_TYPES:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"未知 Agent: {name}"})

    from src.kernel.repo_key import to_repo_key
    from src.domains.mgmt.user.db import resolve_managed_repo_key
    repo_key = resolve_managed_repo_key(owner, repo) or to_repo_key(f"{owner}/{repo}")
    from src.api.deps import check_repo_write_access
    check_repo_write_access(user, repo_key, "repo.settings.write")
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        from src.kernel.domain_read import runtime_lib as _rt_lib_cs
        from src.kernel import cross_write as _xw_cs
        _cs_n: dict = {}
        _rt_cs = _rt_lib_cs(foreign_only=True)
        _cs_done = False
        if _rt_cs is not None:
            _rt_cs_ok = _rt_cs

            def _apply_cs() -> None:
                _cs_n["n"] = _rt_cs_ok.clear_agent_session_runtime(repo_key, name)

            _cs_done = _xw_cs.submit_if_lib(
                _rt_cs_ok, "runtime", "agent_session_runtime_clear",
                f"agent-sess-clear:{repo_key}:{name}", {"repo_key": repo_key, "agent_type": name},
                _apply_cs, log)
        if _cs_done:
            updated = int(_cs_n.get("n") or 0)
        else:
            updated = _rt_agents.exec_any("devops_session_reset_runtime_session", (repo_key, name))
        db.commit()
    log.info(f"Agent session cleaned: repo={repo_key}, agent={name}, rows={updated}")
    return {"message": "Agent 会话已清理（runtime_session_id 已置空）", "cleaned": updated > 0, "agent_type": name}

@router.put("/{name}/{owner}/{repo}", operation_id="agents_update", summary="Update agent config", description="Updates the agent session config (engine/skill/IM bindings).")
@audited
async def update_agent_config(name: str, owner: str, repo: str, body: AgentConfig,
                              user: dict = Depends(require_no_session_token)):
    if name not in AGENT_TYPES:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"未知 Agent: {name}"})

    from src.kernel.repo_key import to_repo_key
    from src.domains.mgmt.user.db import resolve_managed_repo_key
    repo_key = resolve_managed_repo_key(owner, repo) or to_repo_key(f"{owner}/{repo}")
    from src.api.deps import check_repo_write_access
    check_repo_write_access(user, repo_key, "repo.settings.write")

    app_secret = ""

    from src.kernel.session_manager import db, db_lock

    old_app_id = ""
    _vod_unbind_session_id = ""
    _vod_unbind_released = False
    _vod_im_unbind = bool(name == "vod" and body.im_unbind)
    if _vod_im_unbind:
        old_app_id, _vod_unbind_session_id, _vod_unbind_released = _unbind_vod_im(repo_key)
    elif name == "vod" and body.im_app_id:
        app_secret = body.im_app_secret
        _inst = _active_repo_installation(repo_key)
        _inst_cfg = (_inst.get("config") or {})
        old_app_id = str(_inst_cfg.get("app_id", "") or "")
        if app_secret == "********":
            app_secret = str(_inst_cfg.get("app_secret", "") or "")
        if app_secret:
            from src.domains.runtime.public import im_db_connection as _ew_db_conn
            _conn = _ew_db_conn()
            try:
                _holders = _conn.execute(
                    "SELECT scope FROM grape_t_channel_installation WHERE legacy_app_id=? AND status='active'",
                    (body.im_app_id,)).fetchall()
            finally:
                _conn.close()
            if any(str(r[0]) == "user" for r in _holders):
                raise HTTPException(status_code=400, detail={"code": 400, "message": "该凭证已被 Chat Agent 使用，不能同时绑定 VOD Agent 和 Chat Agent"})
            if old_app_id and old_app_id != body.im_app_id:
                from src.kernel.domain_read import runtime_lib as _rt_lib_vr
                from src.kernel import cross_write as _xw_vr
                _vc_done = False
                _rt_vr = _rt_lib_vr(foreign_only=True)
                if _rt_vr is not None:
                    _rt_vr_ok = _rt_vr
                    _vc_done = _xw_vr.submit_if_lib(
                        _rt_vr_ok, "runtime", "vod_conversations_delete",
                        f"vod-conv-del-repo:{repo_key}", {"repo_key": repo_key},
                        lambda: _rt_vr_ok.delete_vod_conversations(repo_key=repo_key), log)
                if not _vc_done:
                    _rt_agents.vod_conversations_delete_by_repo(repo_key)
                log.info(f"VOD IM: cleaned conversations for {repo_key}")

    if _vod_im_unbind and body.backends is None and not body.skill and not body.skill_id and body.subscribe_events is None:
        session_id = _vod_unbind_session_id
        if not session_id:
            from src.api.session_store import upsert_agent_session
            session_id = upsert_agent_session(
                repo_key=repo_key, agent_type=name,
            )
        return {"message": "Agent 配置已更新", "session_id": session_id}

    _cleared_selector = False
    if body.backends is not None:
        from src.domains.runtime.public import resolve_instance_id, scope_of_runtime
        from src.domains.mgmt.user.db import get_runtime_id_by_name
        rids = []
        for bn in body.backends:
            from src.kernel.engine_uid import is_uid_str
            if isinstance(bn, str) and is_uid_str(bn.strip()):
                from src.domains.mgmt.user.db import get_runtime_id_by_engine_uid
                _rid = get_runtime_id_by_engine_uid(bn.strip().lower())
                if not _rid:
                    raise HTTPException(status_code=400, detail={
                        "code": 400, "message": f"引擎 uid 无效: {bn.strip()}（请从引擎详情面板复制有效 uid）"})
                rids.append(_rid)
                continue
            _rid = None
            try:
                _rid = int(bn)
                from src.kernel.domain_read import runtime_lib as _rt_lib_ex
                _ex_lib = _rt_lib_ex(foreign_only=True)
                if _ex_lib is not None:
                    if not _ex_lib.read_one("runtime_exists", (_rid,)):
                        _rid = None
                else:
                    with db_lock:
                        c2 = db.cursor()
                        _rt_agents.read_one_any("runtime_exists_any", (_rid,))
                        if not c2.fetchone():
                            _rid = None
            except (ValueError, TypeError):
                pass
            if _rid is None:
                _rid = resolve_instance_id(bn)
            if _rid is None:
                _rid = get_runtime_id_by_name(bn)
            if not _rid:
                raise HTTPException(status_code=400, detail={"code": 400, "message": f"未知引擎: {bn}"})
            rids.append(_rid)
        if not rids:
            try:
                from src.domains.mgmt.pipeline_config import get_pipeline_config
                def _fetch_dev_scene_row(_rk):
                    from src.kernel.session_manager import db as _sdb, db_lock as _sdl
                    with _sdl:
                        _c1 = _sdb.cursor()
                        _c1.execute("SELECT dev_scene FROM managed_repos WHERE repo_key=?", (_rk,))
                        return _c1.fetchone()
                _dev_scene_row = await asyncio.to_thread(_fetch_dev_scene_row, repo_key)
                _ds = (_dev_scene_row[0] if _dev_scene_row else "") or ""
                if _ds:
                    _pc = get_pipeline_config(_ds, repo_key=repo_key)
                    if _pc and not _pc.get("fallback"):
                        for _n in _pc.get("nodes") or []:
                            if (_n.get("tag") or _n.get("id", "")) == name:
                                _sv = _n.get("engine_selector") or {}
                                if isinstance(_sv, dict) and _sv.get("tags"):
                                    raise HTTPException(status_code=400, detail={
                                        "code": 400, "message": (
                                            "该 Agent 当前为标签(selector)模式，空引擎清单保存会静默离开标签模式"
                                            "（变为全广播）——请改为显式选择引擎清单，或在场景编辑中调整/清除标签后重试"
                                            "（Issue #1208）")})
                                break
            except HTTPException:
                raise
            except Exception as _pre_e:
                log.warning(f"Agent engine config: selector mode precheck failed: {_pre_e}")
        try:
            _, _had_sel = _update_scene_engine_ids(repo_key, name, rids, user.get("id", 0))
            _cleared_selector = bool(_had_sel)
        except HTTPException:
            raise
        except Exception as e:
            log.warning(f"Agent engine config: update scene node failed: {e}")
        try:
            from datetime import datetime, timezone
            with db_lock:
                c3 = db.cursor()
                c3.execute("SELECT dev_scene FROM managed_repos WHERE repo_key=?", (repo_key,))
                _r = c3.fetchone()
                _dev_scene = _r[0] if _r else ""
            if _dev_scene:
                with db_lock:
                    c3.execute(
                        "SELECT id FROM devops_pipeline_scene WHERE scene_id=? AND repo_key=? LIMIT 1",
                        (_dev_scene, repo_key))
                    _sr = c3.fetchone()
                if _sr:
                    _now = datetime.now(timezone.utc).isoformat()
                    from src.kernel.domain_read import runtime_lib as _rt_lib_dl
                    from src.kernel import cross_write as _xw_dl
                    _dl_n: dict = {}
                    _dl_done = False
                    _rt_dl = _rt_lib_dl(foreign_only=True)
                    with db_lock:
                        if _rt_dl is not None:
                            _rt_dl_ok = _rt_dl

                            def _apply_dl() -> None:
                                _dl_n["n"] = _rt_dl_ok.mark_detach_rebound(_sr[0], name, _now)

                            _dl_done = _xw_dl.submit_if_lib(
                                _rt_dl_ok, "runtime", "detach_log_rebound",
                                f"detach-rebound:{_sr[0]}:{name}", {"scene_row_id": _sr[0],
                                                                    "node_tag": name, "rebound_at": _now},
                                _apply_dl, log)
                        if not _dl_done:
                            _dl_n["n"] = _rt_agents.scene_detach_log_rebound(_sr[0], name, _now)
                    if _dl_n.get("n"):
                        log.info(f"Agent engine rebind: marked {_dl_n['n']} detach hints rebound (scene={_dev_scene}, node={name})")
        except Exception as _re:
            log.warning(f"Agent engine rebind: mark rebound failed: {_re}")
        log.info(f"Agent engine configured: {repo_key}:{name} -> {rids}")

    with db_lock:
        c = db.cursor()
        try:
            from src.domains.mgmt.user.db import ensure_default_backend, get_runtime_id_by_name
            from src.domains.runtime.public import resolve_instance_id, scope_of_runtime
            _backend_for_rid = body.backend
            if not _backend_for_rid and body.backends:
                _backend_for_rid = body.backends[0]
            runtime_id = resolve_instance_id(_backend_for_rid) if _backend_for_rid else None
            if runtime_id is not None:
                _scope = scope_of_runtime(runtime_id)
                if _scope == "user":
                    raise HTTPException(status_code=400, detail={"code": 400, "message": f"DevOps Agent 只能绑定仓库/全局引擎，所选为个人引擎: {_backend_for_rid}"})
            else:
                runtime_id = resolve_instance_id(_backend_for_rid)
                if runtime_id is not None:
                    pass
                else:
                    runtime_id = get_runtime_id_by_name(_backend_for_rid) or ensure_default_backend(_backend_for_rid or "opencode") or 0
            skill_id = 0
            skill_name_for_save = ""
            if body.skill_id:
                from src.domains.mgmt.user.db import get_skill_by_id
                _sk = get_skill_by_id(body.skill_id)
                if _sk:
                    skill_id = body.skill_id
                    skill_name_for_save = _sk.get("skill_name") or ""
                else:
                    log.warning(f"Agent config: skill_id={body.skill_id} not found or inactive, ignoring")
            elif body.skill:
                from src.kernel.session_manager import db as _db, db_lock as _db_lock
                def _find_skill(scope, owner_id=""):
                    with _db_lock:
                        _c = _db.cursor()
                        _owners = []
                        if owner_id:
                            from src.kernel.repo_key import from_repo_key
                            _owners = list(dict.fromkeys([owner_id, from_repo_key(owner_id)]))
                        return _rt_agents.skill_id_by_name_scope(body.skill, scope, _owners)

                if getattr(body, "skill_scope", "") == "repo":
                    skill_id = _find_skill("repo", repo_key)
                elif getattr(body, "skill_scope", "") == "official":
                    skill_id = _find_skill("official")
                elif getattr(body, "skill_scope", "") == "user":
                    skill_id = _find_skill("user", str(user["id"]))
                else:
                    skill_id = _find_skill("repo", repo_key)
                    if not skill_id:
                        skill_id = _find_skill("official")
                skill_name_for_save = body.skill
            if body.enable is not None:
                _enable = 1 if body.enable else 0
            else:
                from src.api.session_store import get_agent_type_enable
                _enable = get_agent_type_enable(name)
            from src.api.session_store import upsert_agent_session
            session_id = upsert_agent_session(
                repo_key=repo_key, agent_type=name,
                runtime_id=runtime_id, skill=skill_name_for_save, skill_id=skill_id,
                status="idle",
                enable=_enable,
                subscribe_events=json.dumps(body.subscribe_events, ensure_ascii=False) if body.subscribe_events is not None else "[]",
            )
            db.commit()
        except Exception as e:
            raise HTTPException(status_code=500, detail={"code": 500, "message": INTERNAL_ERROR_MESSAGE}) from e

    if name == "vod" and body.im_app_id and app_secret:
        try:
            from src.domains.runtime.public import revoke_installation, sync_installation
            if sync_installation("repo", repo_key=repo_key, app_id=body.im_app_id,
                                        app_secret=app_secret):
                log.info(f"VOD IM: grape_t_channel_installation synced for {repo_key}")
            if old_app_id and old_app_id != body.im_app_id:
                revoke_installation("repo", repo_key=repo_key, app_id=old_app_id)
            try:
                from src.domains.mgmt.auth import audit as auth_audit
                auth_audit.log_audit("im_installation_change",
                                     user_id=int(user["id"]), operator_id=int(user["id"]),
                                     detail={"action": "credential_save", "provider": "feishu",
                                             "scope": "repo", "repo": repo_key,
                                             "app_ref": str(body.im_app_id or "")[:8]})
            except Exception as _ae:
                log.warning(f"VOD IM audit log failed: {_ae}")
        except Exception as e:
            log.warning(f"VOD IM: sync grape_t_channel_installation failed: {e}")

    if _cleared_selector:
        return {"message": (
                    "Agent 配置已更新（原标签(selector)模式已被引擎清单保存覆盖，"
                    "engine_selector 已清空——如需标签模式请在场景编辑中重新配置标签，Issue #1208）"),
                "session_id": session_id, "cleared_selector": True}
    return {"message": "Agent 配置已更新", "session_id": session_id}

def _active_repo_installation(repo_key: str) -> dict:
    try:
        from src.domains.runtime.public import get_active_installation
        return get_active_installation("repo", repo_key=repo_key) or {}
    except Exception as e:
        log.warning(f"VOD IM: read installation failed: {e}")
        return {}



add_subgroup_routes(router)
