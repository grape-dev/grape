import contextlib
import time
from fastapi import APIRouter, Depends, Query
from src.api.deps import require_no_session_token
from src.kernel.time_utils import normalize_event_time
from src.kernel.agent_roles import ROLES, role_to_legacy
from src.kernel.config import log
from src.kernel.issue_ident import native_issue_number, is_native_issue_ident
from src.domains.runtime.pipeline.owner_display import resolve_human_owner
from src.kernel.subgroup_routing import add_subgroup_routes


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


router = APIRouter(prefix="/api/pipeline", tags=["pipeline"])

AGENT_ORDER = [role_to_legacy(r) for r in ROLES]
AGENT_LABELS = ["VOD", "Issue", "Coding", "QA", "SRE"]


from src.domains.runtime.db_read import runtime_read_cursor as _runtime_read_cursor


@contextlib.contextmanager
def _read_cursor(db=None):
    db = _rt_db if db is None else db
    if type(db) is _DomainDbProxy:
        with _runtime_read_cursor() as c:
            yield c
        return
    from src.kernel import session_manager
    with session_manager.db_lock:
        c = db.cursor()
        try:
            yield c
        finally:
            try:
                c.close()
            except Exception:
                pass

from src.domains.runtime.pipeline_status import EVENT_STATUS_MAP as STAGE_STATUS_MAP

from src.domains.runtime.pipeline import title_backfill as _title_backfill
from src.domains.runtime.pipeline.title_backfill import (
    _EVENT_TYPE_NAMES,
    _PLACEHOLDER_PREFIXES,
    _TITLE_MARKER_QUERY_CHUNK,
    _TITLE_NEG_CACHE,
    _TITLE_NEG_CACHE_MAX,
    _TITLE_REAL_CACHE,
    _TITLE_WRITEBACK_GUARD,
    _is_placeholder_title,
    _issue_number_of,
    _title_marker_fresh,
    _title_neg_cache_put,
    _title_negative_ttl,
    _title_real_cache_put,
)


def _backfill_window_titles(repo_key: str, repo_keys: list, title_map: dict,
                            issue_ids: list, events_by_issue: dict = None,
                            window_size: int = 0) -> dict:
    return _title_backfill.backfill_window_titles(
        repo_key, repo_keys, title_map, issue_ids, events_by_issue, window_size,
        db=_rt_db)



def _get_latest_assignee(issue_events: list) -> str:
    import json as _json
    for e in reversed(issue_events):
        payload = e.get("payload") or ""
        if isinstance(payload, str):
            try:
                payload = _json.loads(payload)
            except Exception:
                payload = {}
        if not isinstance(payload, dict):
            continue
        obj = payload.get("issue") or payload.get("object_attributes") or {}
        if not isinstance(obj, dict):
            continue
        asg = obj.get("assignee", "")
        if isinstance(asg, dict):
            asg = asg.get("username", "") or asg.get("login", "")
        if asg:
            return asg
    return ""


def _resolve_feishu_name(gitcode_user: str, repo_key: str = "") -> str:
    if not gitcode_user:
        return ""
    from src.kernel.repo_key import um_column_for_repo
    _col = um_column_for_repo(repo_key)
    if not _col:
        return gitcode_user
    try:
        from src.domains.mgmt import public as _mgmt_public
        return _mgmt_public.feishu_name_by_platform_column(_col, gitcode_user) or gitcode_user
    except Exception as _e:
        log.debug(f"[pipeline] feishu name resolve failed (user={gitcode_user!r}): {_e}")
        return gitcode_user


def _scene_label_for_event(scene_id: str, get_pipe_cfg, repo_key: str, pipe_cfg_cache: dict) -> str:
    if not scene_id:
        return ""
    try:
        _cfg = get_pipe_cfg(scene_id) if get_pipe_cfg else None
        if not _cfg:
            from src.domains.mgmt.pipeline_config import get_pipeline_config
            _cfg = get_pipeline_config(scene_id, repo_key=repo_key)
            if pipe_cfg_cache is not None:
                pipe_cfg_cache[scene_id] = _cfg
        return (_cfg.get("display_name") or _cfg.get("name", "")) if _cfg else ""
    except Exception:
        return ""


def _get_issue_pipeline(repo_key: str, issue_id: str, events: list,
                        title_map: dict = None, stage_map: dict = None,
                        pipe_cfg_cache: dict = None, get_pipe_cfg=None,
                        bot_usernames: set = None, feishu_name_cache: dict = None,
                        events_by_issue: dict = None, confirm_minutes: int | None = None) -> dict:
    if events_by_issue is not None:
        issue_events = events_by_issue.get(issue_id) or []
    else:
        issue_events = [e for e in events if e.get("issue_id") == issue_id]
    if not issue_events:
        return None

    import re as _re
    _pr_match = _re.match(r'#pr_(\d+)_', issue_id)

    title = ""
    if title_map:
        title = title_map.get(issue_id, "")
    if not title:
        title = issue_events[0].get("title", "") or issue_id
    _is_placeholder = _is_placeholder_title

    if _is_placeholder(title) and (not title_map or issue_id not in title_map):
        _iss_num = _issue_number_of(issue_id)
        if _iss_num is not None:
            try:
                with _read_cursor() as _c:
                    _c.execute("SELECT title FROM issue WHERE repo_key=? AND issue_number=?", (repo_key, _iss_num))
                    _t = _c.fetchone()
                    if _t and _t[0] and not _is_placeholder(_t[0]):
                        title = _t[0]
            except Exception:
                pass
    if _is_placeholder(title):
        for _e in issue_events:
            _et = _e.get("title", "") or ""
            if not _is_placeholder(_et):
                title = _et
                break
    if _is_placeholder(title):
        import json as _json
        for _e in issue_events:
            if _e.get("event_type") != "issue_opened":
                continue
            _pl = _e.get("payload", "")
            if isinstance(_pl, str):
                try:
                    _pl = _json.loads(_pl)
                except Exception:
                    _pl = {}
            if not isinstance(_pl, dict):
                continue
            _obj = _pl.get("object_attributes", {})
            _iss = _pl.get("issue", {})
            _pt = ""
            if isinstance(_obj, dict):
                _pt = _obj.get("title", "") or ""
            if not _pt and isinstance(_iss, dict):
                _pt = _iss.get("title", "") or ""
            if _pt and not _is_placeholder(_pt):
                title = _pt
                break
    if _is_placeholder(title) and _pr_match:
        _pr_num = _pr_match.group(1)
        def _e_id(e):
            return e.get("issue_id", "")
        if events_by_issue is not None:
            _pr_pool = [e for iid, evts in events_by_issue.items()
                        if iid != issue_id and (_re.match(rf'#pr_{_pr_num}_', iid) or iid == f'#pr_{_pr_num}')
                        for e in evts]
        else:
            _pr_pool = [e for e in events
                        if _e_id(e) != issue_id
                        and (_re.match(rf'#pr_{_pr_num}_', _e_id(e)) or _e_id(e) == f'#pr_{_pr_num}')]
        for _e in _pr_pool:
            _et = _e.get("title", "") or ""
            if not _is_placeholder(_et):
                title = _et
                break
    from src.domains.runtime.pipeline_status import (
        compute_node_statuses, STATUS_COMPLETED, STATUS_FAILED, STATUS_RUNNING)

    _st = (stage_map or {}).get(issue_id) or {}
    _stage = _st.get("stage", "")
    _scene_id = _st.get("scene_id", "")
    _pipe_cfg = get_pipe_cfg(_scene_id) if _scene_id and get_pipe_cfg else None
    if not _pipe_cfg and _scene_id:
        from src.domains.mgmt.pipeline_config import get_pipeline_config
        _pipe_cfg = get_pipeline_config(_scene_id, repo_key=repo_key)
        if pipe_cfg_cache is not None:
            pipe_cfg_cache[_scene_id] = _pipe_cfg
    _scene_nodes = (_pipe_cfg or {}).get("nodes", []) or [{"id": a, "tag": a} for a in AGENT_ORDER]

    _nodes, stage_statuses = compute_node_statuses(
        _scene_nodes, issue_events, _stage, repo_key=repo_key, issue_id=issue_id)

    stages = []
    for n in _nodes:
        _le = n.get("latest_event")
        if _le:
            _latest_event = {
                "seq": _le.get("seq", 0),
                "title": _le.get("title", "") or _le.get("event_type", ""),
                "event_type": _le.get("event_type", ""),
                "status": _le.get("status", ""),
                "actor": _le.get("actor", ""),
                "scene_id": _le.get("scene_id", "") or "",
                "scene_name": _scene_label_for_event(_le.get("scene_id", "") or "", get_pipe_cfg, repo_key, pipe_cfg_cache),
                "failed_node": _le.get("failed_node", "") or "",
            }
        else:
            _latest_event = None
        stages.append({"agent": n.get("id", ""),
                       "failed_node": n.get("failed_node", "") or "",
                       "failed_node_name": n.get("failed_node_name", "") or "",
                       "latest_event": _latest_event})

    all_done = all(s == STATUS_COMPLETED for s in stage_statuses)
    any_failed = any(s == STATUS_FAILED for s in stage_statuses)
    any_running = any(s == STATUS_RUNNING for s in stage_statuses)

    if all_done:
        result = "Released"
    elif any_failed:
        result = "Failed"
    elif any_running:
        result = "Processing"
    else:
        result = "Pending"

    involved_agents = [_nodes[i].get("name") or _nodes[i].get("id", "") for i, s in enumerate(stage_statuses) if s > 0]

    current_owner = ""
    def _resolve_feishu_name_cached(name):
        if not name:
            return ""
        if feishu_name_cache is not None and name in feishu_name_cache:
            return feishu_name_cache[name]
        result = _resolve_feishu_name(name, repo_key)
        if feishu_name_cache is not None:
            feishu_name_cache[name] = result
        return result

    _owner_bots = bot_usernames
    if not _owner_bots:
        try:
            from src.domains.mgmt.public import get_all_bot_usernames
            _owner_bots = set(get_all_bot_usernames() or ())
        except Exception as _be:
            log.warning(f"[pipeline] bot username batch fallback failed: {_be}")
            _owner_bots = set()

    _assignee_candidates = []
    if _st and _st.get("assignee"):
        _assignee_candidates.append(_st["assignee"])
    _payload_assignee = _get_latest_assignee(issue_events)
    if _payload_assignee:
        _assignee_candidates.append(_payload_assignee)

    _actor_candidates = []
    _owner_agent = ""
    for i in range(len(stage_statuses) - 1, -1, -1):
        if stage_statuses[i] <= 0:
            continue
        if not _owner_agent:
            _owner_agent = _nodes[i].get("id", "") if i < len(_nodes) else ""
        _actor = str(((stages[i].get("latest_event") or {}).get("actor") or "")).strip()
        if _actor:
            _actor_candidates.append(_actor)
    for _e in issue_events:
        _opener = str(_e.get("actor") or "").strip()
        if _opener:
            _actor_candidates.append(_opener)
            break

    _human_owner = resolve_human_owner(_assignee_candidates, _actor_candidates, _owner_bots)
    if _human_owner:
        current_owner = _resolve_feishu_name_cached(_human_owner)
    elif _owner_agent:
        from src.domains.runtime.pipeline.event_pipeline import get_agent_display_name
        current_owner = get_agent_display_name(_owner_agent)

    stage = (_st.get("stage") if _st else "") or "vod"
    scene_id = (_st.get("scene_id") if _st else "") or _scene_id or ""
    if not scene_id:
        for _e in issue_events:
            _sid = _e.get("scene_id") or ""
            if _sid:
                scene_id = _sid
                break
    from src.domains.runtime.scene_name_resolve import resolve_scene_name
    _operator_scene_name = ""
    try:
        from src.api.session_store import get_carried_context
        _cc = get_carried_context(repo_key, issue_id) or {}
        _operator_scene_name = str(_cc.get("operator_scene_name") or "")
    except Exception as _cce:
        log.debug(f"scene name: carried_context read failed: {_cce}")
    scene_name, scene_name_source = resolve_scene_name(
        scene_id, repo_key=repo_key, operator_name=_operator_scene_name)
    issue_pipeline_config = None
    if scene_id:
        _cfg = get_pipe_cfg(scene_id) if get_pipe_cfg else None
        if not _cfg:
            from src.domains.mgmt.pipeline_config import get_pipeline_config
            _cfg = get_pipeline_config(scene_id, repo_key=repo_key)
        if _cfg:
            issue_pipeline_config = _cfg

    total_duration = 0.0
    for e in issue_events:
        d = e.get("duration")
        if d and isinstance(d, (int, float)):
            total_duration += d

    parent_issue_id = (_st.get("parent_issue_id") if _st else "") or ""

    if _pr_match:
        display_issue_id = f"PR#{_pr_match.group(1)}"
    else:
        display_issue_id = issue_id

    from src.domains.runtime.pipeline_status import attach_stall_state, extract_failed_node
    _failed_node, _failed_node_name = extract_failed_node(_nodes, stage_statuses)
    _out = {
        "issue_id": display_issue_id,
        "failed_node": _failed_node,
        "failed_node_name": _failed_node_name,
        "raw_issue_id": issue_id,
        "title": title,
        "stages": stages,
        "statuses": stage_statuses,
        "result": result,
        "stage": stage,
        "scene_id": scene_id,
        "scene_name": scene_name,
        "scene_name_source": scene_name_source,
        "pipeline_config": issue_pipeline_config,
        "agents": involved_agents,
        "current_owner": current_owner,
        "event_count": len(issue_events),
        "duration": round(total_duration, 1) if total_duration > 0 else None,
        "parent_issue_id": parent_issue_id,
    }
    _issue_native_state = (_st.get("status") if _st else "") or ""
    attach_stall_state(_out, issue_events, stage, _issue_native_state,
                       confirm_minutes=confirm_minutes, issue_state=_issue_native_state)
    try:
        from src.domains.runtime.pipeline_status import attach_observability
        attach_observability(_out, [repo_key], issue_events,
                             issue_state=_issue_native_state, stage=stage,
                             task_status=_issue_native_state)
    except Exception as _obe:
        log.warning(f"issue pipeline observability attach failed: {_obe}")
    return _out


def _running_issue_ids(repo_keys) -> set[str]:
    if isinstance(repo_keys, str):
        repo_keys = [repo_keys]
    try:
        with _read_cursor() as c:
            c.execute(
                "SELECT DISTINCT issue_id FROM agent_tasks WHERE repo_key IN ({}) AND status IN ('queued','dispatched','running') AND issue_id NOT IN ('', '#0')".format(
                    ",".join("?" * len(repo_keys))
                ),
                repo_keys
            )
            return {r[0] for r in c.fetchall()}
    except Exception:
        return set()


def _pipeline_event_pred(alias: str):
    from src.api.pipeline_constants import NON_PIPELINE_EVENT_TYPES
    from src.domains.runtime.pipeline_status import DEDUP_LEFTOVER_STATUSES, SYSTEM_TRACE_EVENT_TYPES

    skip_types = tuple(NON_PIPELINE_EVENT_TYPES) + tuple(SYSTEM_TRACE_EVENT_TYPES)
    skip_statuses = tuple(DEDUP_LEFTOVER_STATUSES) + ("skipped_takeover",)
    _ph_types = ",".join("?" * len(skip_types))
    _ph_statuses = ",".join("?" * len(skip_statuses))
    sql = (
        f"COALESCE({alias}.event_type, '') NOT IN ({_ph_types})"
        f" AND COALESCE({alias}.status, '') NOT IN ({_ph_statuses})"
    )
    return sql, (*skip_types, *skip_statuses)


def _pipeline_window(repo_keys: list, scene_filter: str, need: int):
    _ph = ",".join("?" * len(repo_keys))
    need = max(1, int(need))
    _exclude_clause = " AND e.event_type <> 'admin_action' AND e.issue_id NOT IN ('', '#0')"
    _join = ""
    _scene_clause, _scene_params = "", []
    with _read_cursor() as c:
        if scene_filter:
            c.execute(
                f"SELECT issue_number, scene_id FROM issue WHERE repo_key IN ({_ph})",
                tuple(repo_keys))
            _same, _other = [], []
            for _num, _sid in c.fetchall():
                _sid = (_sid or "").strip()
                if _sid == scene_filter:
                    _same.append("#%s" % _num)
                elif _sid:
                    _other.append("#%s" % _num)
            _parts = []
            _params = []
            if _other:
                _parts.append(" AND e.issue_id NOT IN (%s)" % ",".join("?" * len(_other)))
                _params.extend(_other)
            if _same:
                _parts.append(" AND (e.issue_id IN (%s) OR COALESCE(e.scene_id,'') = ?)"
                              % ",".join("?" * len(_same)))
                _params.extend(_same)
            else:
                _parts.append(" AND COALESCE(e.scene_id,'') = ?")
            _params.append(scene_filter)
            _scene_clause, _scene_params = "".join(_parts), _params
        c.execute(
            f"SELECT e.issue_id, MAX(e.seq) AS m FROM events e {_join} "
            f"WHERE e.repo_key IN ({_ph}){_exclude_clause}{_scene_clause} "
            f"GROUP BY e.issue_id ORDER BY m DESC LIMIT ?",
            (*repo_keys, *_scene_params, need))
        ordered = [r[0] for r in c.fetchall()]
        c.execute(
            f"SELECT COUNT(*) FROM (SELECT e.issue_id FROM events e {_join} "
            f"WHERE e.repo_key IN ({_ph}){_exclude_clause}{_scene_clause} "
            f"GROUP BY e.issue_id) AS total_window",

            (*repo_keys, *_scene_params))
        total = c.fetchone()[0]
        _pred_e, _pred_e_params = _pipeline_event_pred("e")
        _pred_e3, _pred_e3_params = _pipeline_event_pred("e3")
        c.execute(
            f"SELECT DISTINCT e.issue_id, e.agent_type FROM events e {_join} "
            f"WHERE e.repo_key IN ({_ph}){_exclude_clause} AND e.agent_type != ''"
            f"{_scene_clause} AND e.status = 'failed' AND {_pred_e}"
            f" AND NOT EXISTS (SELECT 1 FROM events e3"
            f"                 WHERE e3.repo_key = e.repo_key AND e3.issue_id = e.issue_id"
            f"                   AND e3.agent_type = e.agent_type AND e3.seq > e.seq"
            f"                   AND {_pred_e3})",
            (*repo_keys, *_scene_params, *_pred_e_params, *_pred_e3_params))
        failed_pairs = {(r[0], r[1]) for r in c.fetchall()}
    return ordered, total, failed_pairs


def _scene_node_tags(scene_id: str, repo_key: str, cfg_cache: dict = None) -> set:
    key = ("tags", scene_id)
    if cfg_cache is not None and key in cfg_cache:
        return cfg_cache[key]
    cfg = cfg_cache.get(scene_id) if cfg_cache is not None else None
    if cfg is None and scene_id:
        try:
            from src.domains.mgmt.pipeline_config import get_pipeline_config
            cfg = get_pipeline_config(scene_id, repo_key=repo_key)
        except Exception as _e:
            log.warning(f"[pipeline] scene config load failed (scene={scene_id!r}): {_e}")
            cfg = None
        if cfg_cache is not None:
            cfg_cache[scene_id] = cfg
    tags = set()
    for n in ((cfg or {}).get("nodes") or []):
        if not isinstance(n, dict):
            continue
        for _k in ("tag", "id"):
            _v = str(n.get(_k) or "").strip()
            if _v:
                tags.add(_v)
    if not tags:
        tags = set(AGENT_ORDER)
    if cfg_cache is not None:
        cfg_cache[key] = tags
    return tags


def _resolve_scene_failed_ids(failed_pairs, repo_keys: list, *, repo_key: str = "",
                              cfg_cache: dict = None) -> set:
    pairs = set(failed_pairs or ())
    if not pairs:
        return set()

    def _num_of(issue_id) -> int | None:
        _s = str(issue_id or "")
        return int(_s[1:]) if (_s.startswith("#") and _s[1:].isdigit()) else None

    numbers = sorted({n for n in (_num_of(iid) for iid, _a in pairs) if n is not None})
    scene_of = {}
    if numbers:
        _ph = ",".join("?" * len(repo_keys))
        for _start in range(0, len(numbers), 500):
            _batch = numbers[_start:_start + 500]
            try:
                with _read_cursor() as c:
                    c.execute(
                        f"SELECT issue_number, scene_id FROM issue WHERE repo_key IN ({_ph})"
                        f" AND issue_number IN ({','.join('?' * len(_batch))})",
                        (*repo_keys, *_batch))
                    for num, sid in c.fetchall():
                        scene_of[int(num)] = str(sid or "").strip()
            except Exception as _e:
                log.warning(
                    f"[pipeline] failed-count scene lookup failed "
                    f"(offset={_start}, size={len(_batch)}): {_e}")
    agents_by_scene = {}
    for iid, agent in pairs:
        _n = _num_of(iid)
        _sid = scene_of.get(_n, "") if _n is not None else ""
        agents_by_scene.setdefault(_sid, set()).add(str(agent or ""))
    tags_by_scene = {sid: _scene_node_tags(sid, repo_key, cfg_cache) for sid in agents_by_scene}
    failed_ids = set()
    for iid, agent in pairs:
        _n = _num_of(iid)
        _sid = scene_of.get(_n, "") if _n is not None else ""
        if str(agent or "") in tags_by_scene[_sid]:
            failed_ids.add(iid)
    return failed_ids


def _attach_trace_origins(db, db_lock, events) -> None:
    if not events:
        return
    from src.domains.runtime.pipeline_status import attach_trace_origins_for

    _reader = _runtime_read_cursor if type(db) is _DomainDbProxy else None
    attach_trace_origins_for(db, db_lock, events, reader=_reader)


@router.get("/{owner}/{repo}", operation_id="pipeline_get", summary="Repository pipeline roadmap", description="Repository pipeline roadmap (stage/nodes/events) for the current user. Issue #542: `history_limit` (default 50) caps the returned history items (most recent first); `history_total` carries the untruncated count. Issue #1077-S: optional `scene_id` scopes the whole response (active/history/stats/history_total) to one scene, so the scene detail page is no longer limited by the repo-wide recent window.")
def get_pipeline(owner: str, repo: str,
                 history_limit: int = Query(50, ge=1, le=500, description="history 截断条数（最近优先），默认 50"),
                 history_offset: int = Query(0, ge=0, description="history 偏移量（最近优先起点，0=最新；与 history_limit 组合支持前端增量翻页拉取全量历史）"),
                 scene_id: str = Query("", max_length=128, description="Issue #1077-S：只返回该场景的流水线（含 active/history/统计口径）；空=全仓（旧行为）"),
                 repo_key_q: str = Query("", alias="repo_key", max_length=256,
                                         description="带平台前缀的仓库键（如 github:owner/repo）。给定时只查该平台仓库的数据（同名跨平台仓隔离）；缺省保持跨平台合并（历史行为）"),
                 user: dict = Depends(require_no_session_token)):
    from src.kernel.repo_key import to_repo_key
    _owner_repo = f"{owner}/{repo}"
    _rk_in = str(repo_key_q or "").strip()
    _rk_bare = _rk_in.split(":", 1)[1] if ":" in _rk_in else ""
    _rk_scoped = bool(_rk_bare) and _rk_bare.lower() == _owner_repo.lower()
    repo_key = _rk_in if _rk_scoped else to_repo_key(_owner_repo)

    from src.api.deps import guard_repo_read
    guard_repo_read(user, "repo.pipeline.read", repo_key)

    from src.kernel.repo_key import repo_key_candidates
    _repo_keys = [repo_key] if _rk_scoped else repo_key_candidates(_owner_repo)

    from src.kernel.session_manager import db_lock

    db = _rt_db
    _scene_filter = str(scene_id or "").strip()
    _need = 1 + max(int(history_offset or 0), 0) + int(history_limit)
    _pipe_cfg_cache = {}
    from src.kernel.otel import feature_span
    with feature_span("pipeline.window_pushdown",
                      {"repo_keys": len(_repo_keys), "need": _need,
                       "scene_filter": 1 if _scene_filter else 0}) as _sp_win:
        try:
            _win_ids, _issues_total, _failed_pairs = _pipeline_window(_repo_keys, _scene_filter, _need)
            _failed_ids = _resolve_scene_failed_ids(
                _failed_pairs, _repo_keys, repo_key=repo_key, cfg_cache=_pipe_cfg_cache)
            _pushdown_ok = True
        except Exception as _e:
            log.warning(f"pipeline window pushdown failed, fallback to full load: {_e}")
            _win_ids, _issues_total, _failed_ids, _pushdown_ok = [], None, None, False
        if _sp_win is not None:
            try:
                _sp_win.set_attribute("pipeline.pushdown_ok", bool(_pushdown_ok))
                _sp_win.set_attribute("pipeline.issues_total", int(_issues_total or 0))
                _sp_win.set_attribute("pipeline.window_ids", len(_win_ids or []))
            except Exception as _se:
                log.debug(f"[pipeline] span attribute failed (window): {_se}")

    with feature_span("pipeline.events_query",
                      {"repo_keys": len(_repo_keys),
                       "pushdown": 1 if _pushdown_ok else 0}) as _sp_ev:
        with _read_cursor() as c:
            try:
                _where = ("repo_key IN ({}) AND issue_id NOT IN ('', '#0') "
                          "AND event_type <> 'admin_action'").format(",".join("?" * len(_repo_keys)))
                _params = list(_repo_keys)
                if _pushdown_ok and _win_ids:
                    _where += " AND issue_id IN ({})".format(",".join("?" * len(_win_ids)))
                    _params += list(_win_ids)
                from src.domains.runtime.schema_probe import column_exists as _col_exists
                _failed_col = ("failed_node" if _col_exists(c, "events", "failed_node")
                               else "'' AS failed_node")
                c.execute(
                    "SELECT seq, issue_id, event_type, agent_type, title, summary, status, "
                    "created_at, actor, duration, repo_key, scene_id, completed_at, " + _failed_col + " "
                    f"FROM events WHERE {_where} ORDER BY seq ASC", _params)
                rows = c.fetchall()
            except Exception as e:
                log.warning(f"[pipeline] events query failed (pushdown={_pushdown_ok}): {e}")
                try:
                    if _sp_ev is not None:
                        _sp_ev.set_attribute("pipeline.error", str(e)[:200])
                except Exception as _se:
                    log.debug(f"[pipeline] span attribute failed (error marker): {_se}")
                rows = []
        if _sp_ev is not None:
            try:
                _sp_ev.set_attribute("pipeline.event_rows", len(rows))
            except Exception as _se:
                log.debug(f"[pipeline] span attribute failed (rows): {_se}")

    events = [
        {"seq": r[0], "issue_id": r[1], "event_type": r[2], "agent_type": r[3] or "", "title": r[4],
         "status": r[6], "created_at": normalize_event_time(r[7]), "actor": r[8] or "", "payload": "",
         "duration": r[9], "repo_key": r[10] if len(r) > 10 else repo_key,
         "scene_id": r[11] if len(r) > 11 else "",
         "completed_at": normalize_event_time(r[12]) if len(r) > 12 else "",
         "failed_node": (r[13] or "") if len(r) > 13 else ""}
        for r in rows
    ]

    _attach_trace_origins(db, db_lock, events)

    issue_ids = (_win_ids if _pushdown_ok else list(dict.fromkeys(e["issue_id"] for e in events if e["issue_id"])))

    _title_map = {}
    _stage_map = {}
    if issue_ids:
        _iss_nums = []
        for iid in issue_ids:
            if is_native_issue_ident(iid):
                _iss_nums.append(native_issue_number(iid))
        if _iss_nums:
            with feature_span("pipeline.issue_batch",
                              {"issue_nums": len(_iss_nums), "repo_keys": len(_repo_keys)}) as _sp_is:
                try:
                    with _read_cursor() as c:
                        c.execute(
                            "SELECT issue_number, title, stage, owner_agent, assignee, "
                            "scene_id, parent_issue_id, is_subtask_mode, status "
                            "FROM issue WHERE repo_key IN ({}) AND issue_number IN ({})".format(
                                ",".join("?" * len(_repo_keys)),
                                ",".join("?" * len(_iss_nums))
                            ),
                            (*_repo_keys, *_iss_nums)
                        )
                        for r in c.fetchall():
                            _iid = f"#{r[0]}"
                            _title_map[_iid] = r[1] or ""
                            _stage_map[_iid] = {
                                "stage": r[2] or "", "owner_agent": r[3] or "",
                                "assignee": r[4] or "", "scene_id": r[5] or "",
                                "parent_issue_id": r[6] or "", "is_subtask_mode": r[7] or 0,
                                "status": r[8] if len(r) > 8 else "",
                            }
                except Exception:
                    pass
                if _sp_is is not None:
                    try:
                        _sp_is.set_attribute("pipeline.issue_rows", len(_stage_map))
                    except Exception as _se:
                        log.debug(f"[pipeline] span attribute failed (issue rows): {_se}")

    from src.domains.mgmt.pipeline_config import get_pipeline_config
    def _get_pipe_cfg(scene_id):
        if scene_id not in _pipe_cfg_cache:
            _pipe_cfg_cache[scene_id] = get_pipeline_config(scene_id, repo_key=repo_key) if scene_id else None
        return _pipe_cfg_cache[scene_id]

    _bot_usernames = set()
    try:
        from src.domains.mgmt import public as _mgmt_public_bots
        _bot_usernames = set(_mgmt_public_bots.repo_bot_usernames_any(_repo_keys))
        _bot_usernames |= set(_mgmt_public_bots.get_all_bot_usernames() or ())
    except Exception as _e:
        log.warning(f"[pipeline] bot_username batch query failed: {_e}")

    _feishu_name_cache = {}

    _events_by_issue = {}
    for e in events:
        _events_by_issue.setdefault(e["issue_id"], []).append(e)
    try:
        if _pushdown_ok:
            _window_src = _win_ids
        else:
            _seq_by_id = {iid: max((e.get("seq") or 0) for e in evts)
                          for iid, evts in _events_by_issue.items()}
            _window_src = sorted(issue_ids, key=lambda x: _seq_by_id.get(x, 0),
                                 reverse=True)
        _title_map = _backfill_window_titles(
            repo_key, _repo_keys, _title_map, _window_src,
            _events_by_issue, window_size=_need)
    except Exception as e:
        log.warning(f"[pipeline] title backfill skipped (degrade to placeholder): {e}")
    _confirm_minutes = None
    try:
        from src.api.patrol import patrol_runtime_config
        _confirm_minutes = int((patrol_runtime_config() or {}).get("confirm_minutes"))
    except Exception as e:
        log.warning(f"[pipeline] confirm_minutes read failed, fallback to default: {e}")
        _confirm_minutes = None
    pipelines = [_get_issue_pipeline(
        repo_key, iid, events,
        _title_map, _stage_map, _pipe_cfg_cache, _get_pipe_cfg,
        _bot_usernames, _feishu_name_cache, _events_by_issue,
        confirm_minutes=_confirm_minutes
    ) for iid in (_win_ids if _pushdown_ok else issue_ids)]
    pipelines = [p for p in pipelines if p is not None]

    if not _pushdown_ok and _scene_filter:
        pipelines = [p for p in pipelines if str(p.get("scene_id") or "") == _scene_filter]

    tasks_without_events = []
    _issue_ids_set = set(issue_ids)
    try:
        with _read_cursor() as c:
            c.execute(
                "SELECT i.issue_number, i.title FROM issue i "
                "WHERE i.repo_key=? AND i.status IN ('active','processing') AND i.issue_number > 0 "
                "AND NOT EXISTS (SELECT 1 FROM events e "
                "                WHERE e.repo_key=i.repo_key AND e.issue_id='#'||i.issue_number) "
                "LIMIT 200",
                (repo_key,)
            )
            for r in c.fetchall():
                tasks_without_events.append({"issue_id": f"#{r[0]}", "title": r[1] or ""})
    except Exception:
        pass

    _max_seq_cache = {iid: max((e["seq"] for e in evts), default=0) for iid, evts in _events_by_issue.items()}
    pipelines.sort(key=lambda p: _max_seq_cache.get(p.get("raw_issue_id") or p["issue_id"], 0), reverse=True)


    running_issues = _running_issue_ids(_repo_keys)
    for p in pipelines:
        p["executing"] = (p.get("raw_issue_id") or p["issue_id"]) in running_issues

    active = pipelines[0] if pipelines else None
    if _pushdown_ok and _issues_total is not None:
        history_total = _issues_total - 1 if _issues_total > 1 else 0
    else:
        history_total = len(pipelines) - 1 if len(pipelines) > 1 else 0
    _offset = min(max(int(history_offset or 0), 0), history_total)
    _h_start = 1 + _offset
    _h_end = _h_start + history_limit
    history = pipelines[_h_start:_h_end] if len(pipelines) > 1 else []
    _has_more = (_offset + history_limit) < history_total

    from src.domains.mgmt.pipeline_config import get_pipeline_config
    _scene_cfg_id = ""
    pipeline_config = get_pipeline_config(_scene_cfg_id) if _scene_cfg_id else None

    _actual_repo_key = repo_key
    if events:
        _actual_repo_key = events[0].get("repo_key", repo_key) or repo_key

    from src.kernel.repo_key import from_repo_key
    return {
        "repo": from_repo_key(_actual_repo_key),
        "repo_key": _actual_repo_key,
        "active": active,
        "history": history,
        "history_total": history_total,
        "history_limit": history_limit,
        "history_offset": _offset,
        "history_has_more": _has_more,
        "active_count": 1 if active and active["result"] in ("Processing", "Pending") else 0,
        "today_count": (_issues_total if _pushdown_ok and _issues_total is not None else len(pipelines)),
        "failed_count": (len(_failed_ids) if _pushdown_ok and _failed_ids is not None
                         else len([p for p in pipelines if p["result"] == "Failed"])),
        "scene_id": _scene_filter,
        "pipeline_config": pipeline_config,
        "tasks_without_events": tasks_without_events,
        "has_tasks_without_events": len(tasks_without_events) > 0,
    }



add_subgroup_routes(router)
