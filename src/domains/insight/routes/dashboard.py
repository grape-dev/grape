
import hashlib
import threading
from collections import OrderedDict

from fastapi import APIRouter, Depends, Header, HTTPException, Request

from src.kernel.host_identity import engine_host

from src.api.deps import (check_repo_access, get_user_or_none,
                          require_admin as _require_admin,
                          require_no_session_token, require_org_member)

from src.kernel.time_utils import normalize_event_time, db_now_str
from src.domains.insight.observability.engine_probe import get_probe_results
from src.kernel.config import log
from src.domains.runtime.agents.failure_info import parse_failure_info

from src.domains.runtime import public as _rt_dash
from src.domains.mgmt import public as _mgmt_dash
from src.kernel.subgroup_routing import add_subgroup_routes

_LOCAL_HOSTNAME_CACHE = {"v": None}

def require_admin(
    request: Request = None,
    authorization: str = Header(None),
    _contract_visibility: dict | None = Depends(get_user_or_none),
) -> dict:
    return _require_admin(request=request, authorization=authorization)



def _parse_role_tags(raw: str) -> list:
    raw = (raw or "").strip()
    if not raw:
        return []
    try:
        import json as _json
        v = _json.loads(raw)
        if isinstance(v, list):
            return [str(t).strip() for t in v if str(t).strip()]
        if isinstance(v, str):
            raw = v
    except Exception:
        pass
    return [t.strip() for t in raw.split(",") if t.strip()]


def _local_hostname() -> str:
    if _LOCAL_HOSTNAME_CACHE["v"] is None:
        try:
            import socket as _socket
            _LOCAL_HOSTNAME_CACHE["v"] = _socket.gethostname() or ""
        except Exception:
            _LOCAL_HOSTNAME_CACHE["v"] = ""
    return _LOCAL_HOSTNAME_CACHE["v"]


router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])

def _ops_repo_scope(user: dict, repo: str, require_repo: bool = False):
    from src.domains.mgmt.auth.platform_admin import is_platform_admin_user
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key(str(repo or "").strip()) if str(repo or "").strip() else ""
    if is_platform_admin_user(user):
        return rk, True
    if rk:
        check_repo_access(user, rk)
        return rk, False
    if require_repo:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "REPO_REQUIRED", "message": "repo is required"})
    return "", False


def _ops_repo_keys(user: dict, repo: str, is_admin: bool) -> list:
    if repo:
        _base = repo.split(":", 1)[1] if ":" in repo else repo
        return repo_key_candidates(_base)
    if is_admin:
        return []
    from src.domains.insight.observability.overview import visible_repo_keys
    _vis = sorted(visible_repo_keys(user))
    return _vis if _vis else ["__no_visible_repo__"]


def _stuck_minutes() -> int:
    from src.kernel.config import get_stuck_threshold_minutes
    return get_stuck_threshold_minutes()

_BW_SNAPSHOT = {"ts": 0.0, "bytes": 0}

_ERROR_CODE_I18N_CACHE: dict | None = None

def _load_error_code_i18n() -> dict:
    global _ERROR_CODE_I18N_CACHE
    if _ERROR_CODE_I18N_CACHE is not None:
        return _ERROR_CODE_I18N_CACHE
    import json as _json, os
    _result = {}
    _here = os.path.dirname(__file__)
    _locales_dir = ""
    for _ups in (("..", "..", ".."), ("..", "..", "..", "..")):
        _api_root = os.path.join(_here, *_ups, "api")
        for _sub in (("frontend", "shell", "locales"), ("static", "locales")):
            _cand = os.path.join(_api_root, *_sub)
            if os.path.isdir(_cand):
                _locales_dir = _cand
                break
        if _locales_dir:
            break
    for _lang in ("zh", "en"):
        _path = os.path.join(_locales_dir, _lang, "app.json")
        try:
            with open(_path, "r", encoding="utf-8") as _f:
                _data = _json.loads(_f.read())
                _singular = _data.get("error", {})
                _plural = _data.get("errors", {})
                _merged = {}
                if isinstance(_singular, dict):
                    _merged.update(_singular)
                if isinstance(_plural, dict):
                    _merged.update(_plural)
                _result[_lang] = _merged
        except Exception:
            _result[_lang] = {}
    _ERROR_CODE_I18N_CACHE = _result
    return _result

def _resolve_error_messages(errors: list, lang: str = "zh") -> list:
    if not errors:
        return errors
    _i18n = _load_error_code_i18n()
    _lang_map = _i18n.get(lang, {})
    _result = []
    for _e in errors:
        if isinstance(_e, dict):
            _code = _e.get("error_code", "")
            if _code and _code in _lang_map:
                _e["localized_message"] = _lang_map[_code]
            _result.append(_e)
        else:
            _result.append(_e)
    return _result

def _local_bandwidth() -> tuple:
    global _BW_SNAPSHOT
    try:
        import os as _os
        import time as _t
        import psutil as _ps
        _per = _ps.net_io_counters(pernic=True)
        _cur_bytes = 0
        for _name, _cnt in _per.items():
            if _name == "lo":
                continue
            _cur_bytes += _cnt.bytes_recv + _cnt.bytes_sent
        _now = _t.time()
        _prev_ts = _BW_SNAPSHOT["ts"]
        _prev_bytes = _BW_SNAPSHOT["bytes"]
        _BW_SNAPSHOT["ts"] = _now
        _BW_SNAPSHOT["bytes"] = _cur_bytes
        if _prev_ts <= 0 or _prev_bytes <= 0:
            return 0.0, 0.0
        _dt = _now - _prev_ts
        _db = _cur_bytes - _prev_bytes
        if _dt <= 0 or _db < 0:
            return 0.0, 0.0
        _mbps = _db * 8 / _dt / 1e6
        _thr = float(_os.environ.get("RUNTIME_BANDWIDTH_THRESHOLD_MBPS", "10"))
        if _thr <= 0:
            return 0.0, round(_mbps, 1)
        _pct = round(min(_mbps / _thr * 100, 100.0), 1)
        return _pct, round(_mbps, 1)
    except Exception:
        return 0.0, 0.0

import re

def _efficiency_bot_usernames() -> set:
    try:
        from src.domains.mgmt.public import get_all_bot_usernames
        return {u for u in (get_all_bot_usernames() or []) if u}
    except Exception as e:
        log.warning(f"Dashboard efficiency: bot usernames load failed: {e}")
        return set()

_UNASSIGNED_LABEL = "(未归属)"

_BOT_NAME_RE = re.compile(r"(?:^|[-_])bot$", re.IGNORECASE)

def _is_bot_name(name: str) -> bool:
    n = (name or "").strip()
    return bool(n) and bool(_BOT_NAME_RE.search(n))

def _efficiency_uid_name_loader(c):
    cache: dict = {}

    def _load(uids) -> dict:
        todo = sorted({u for u in uids if u and u not in cache})
        for i in range(0, len(todo), 500):
            part = todo[i:i + 500]
            _ph = ",".join("?" * len(part))
            for uid, name in _mgmt_dash.account_names_by_ids(part).items():
                cache[uid] = name
        return cache

    return _load

@router.get("/efficiency", operation_id="dashboard_efficiency", summary="Efficiency board (deprecated)",
            deprecated=True,
            description="**Deprecated（2026-11-09）**：由 `GET /efficiency/board`（flow efficiency 10 卡）"
                        "取代，前端已切换；本端点保留 6 个月兼容期，仅返回旧的按协作者表。\n\n"
                        "Issue #1229: per-contributor aggregation for the current repo — "
            "issues opened / completed (issue table, creator with assignee fallback) "
            "plus LLM token usage attributed via task->issue creator chain "
            "(obs_llm_usage run_kind='task'; total = input+output+cache_read+cache_write). "
            "Bots and subtask rows are excluded; empty contributors = empty state.")
def get_efficiency_board(repo: str = "", limit: int = 50,
                         user: dict = Depends(require_org_member)):
    from src.kernel.repo_key import to_repo_key, repo_key_candidates
    from src.kernel.bulk_read import reader

    repo_keys = []
    repo_key_out = ""
    if repo and repo.strip():
        _base = repo.split(":", 1)[1] if ":" in repo else repo
        repo_keys = repo_key_candidates(_base)
        _prov_in = repo.split(":", 1)[0] if ":" in repo else ""
        repo_key_out = to_repo_key(_base, provider=_prov_in) if _prov_in else to_repo_key(_base)

    out = {
        "repo": repo_key_out,
        "total_issues": 0,
        "completed_issues": 0,
        "total_tokens": 0,
        "contributors": [],
    }
    if not repo_keys:
        return out

    try:
        from src.api.deps import check_repo_access
        check_repo_access(user, repo_key_out)
    except Exception as e:
        log.warning(f"Dashboard efficiency: repo access check failed: {e}")
        raise

    _rk_ph = ",".join("?" * len(repo_keys))
    _bots = _efficiency_bot_usernames()

    def _is_contributor(name: str) -> bool:
        return (bool(name) and name != "unknown" and not _is_bot_name(name)
                and name not in _bots)

    contrib: dict = {}
    load_uid_names = None
    try:
        load_uid_names = _efficiency_uid_name_loader(None)
        _rows = _rt_dash.dashboard_issue_contrib(repo_keys)
        _uid_names = load_uid_names(r[2] for r in _rows)
        for creator, assignee, uid, cnt, done in _rows:
            name = creator.strip() or assignee.strip() or _uid_names.get(uid, "")
            if not name:
                name = _UNASSIGNED_LABEL
            elif not _is_contributor(name):
                continue
            slot = contrib.setdefault(
                name, {"issues": 0, "completed": 0, "input": 0, "output": 0, "cache": 0})
            slot["issues"] += int(cnt or 0)
            slot["completed"] += int(done or 0)
    except Exception as e:
        log.warning(f"Dashboard efficiency: issue aggregate failed: {e}")

    try:
        with reader("insight") as c:
            if load_uid_names is None:
                load_uid_names = _efficiency_uid_name_loader(c)
            c.execute(
                "SELECT u.task_id, SUM(u.input_tokens), SUM(u.output_tokens),"
                " SUM(u.cache_read_tokens), SUM(u.cache_write_tokens)"
                " FROM obs_llm_usage u WHERE u.run_kind='task'"
                f" AND u.repo_key IN ({_rk_ph}) GROUP BY u.task_id",
                tuple(repo_keys))
            task_tokens = {
                r[0]: (int(r[1] or 0), int(r[2] or 0), int(r[3] or 0), int(r[4] or 0))
                for r in c.fetchall()
            }
            _task_items = list(task_tokens.items())
            _task_rows = _rt_dash.dashboard_task_issue_rows([tid for tid, _ in _task_items])
            _uid_names = load_uid_names(r[3] for r in _task_rows)
            for task_id, created_by, assignee, uid, is_sub, issue_id in _task_rows:
                name = ((created_by or "").strip() or (assignee or "").strip()
                        or _uid_names.get(uid or 0, ""))
                if is_sub:
                    continue
                if not name:
                    if issue_id is None:
                        continue
                    name = _UNASSIGNED_LABEL
                elif not _is_contributor(name):
                    continue
                slot = contrib.setdefault(
                    name, {"issues": 0, "completed": 0, "input": 0, "output": 0, "cache": 0})
                it, ot, cr, cw = task_tokens.get(task_id, (0, 0, 0, 0))
                slot["input"] += it
                slot["output"] += ot
                slot["cache"] += cr + cw
    except Exception as e:
        log.warning(f"Dashboard efficiency: token aggregate failed: {e}")

    rows = []
    for name, d in contrib.items():
        total = int(d["input"]) + int(d["output"]) + int(d.get("cache", 0))
        rows.append({
            "user": name,
            "issues": int(d["issues"]),
            "completed": int(d["completed"]),
            "input_tokens": int(d["input"]),
            "output_tokens": int(d["output"]),
            "total_tokens": total,
        })
    rows.sort(key=lambda r: (-r["issues"], -r["total_tokens"], r["user"]))
    try:
        _limit = max(1, min(int(limit or 50), 200))
    except (TypeError, ValueError):
        _limit = 50
    out["contributors"] = rows[:_limit]
    out["total_issues"] = sum(r["issues"] for r in rows)
    out["completed_issues"] = sum(r["completed"] for r in rows)
    out["total_tokens"] = sum(r["total_tokens"] for r in rows)
    return out

@router.get("/ops/engine-select-explain", operation_id="dashboard_ops_engine_select_explain",
            summary="Engine selection explain", description="Issue #605: explain engine dispatch candidates "
            "for a (repo, agent_type, scene) — bound engines, per-candidate filter reasons, "
            "broadcast pool and legacy selection result. Read-only.")
def get_engine_select_explain(repo: str = "", agent_type: str = "vod", scene_id: str = "",
                              user: dict = Depends(require_org_member)):
    repo, _ = _ops_repo_scope(user, repo, require_repo=True)
    from src.domains.runtime.public import explain_engine_selection
    try:
        return {"ok": True, **explain_engine_selection(repo, agent_type, scene_id=scene_id)}
    except Exception as e:
        log.warning(f"Dashboard: engine-select-explain failed: {e}")
        return {"ok": False, "error": str(e)[:200]}

@router.get("/efficiency/board", operation_id="dashboard_efficiency_board",
            summary="Efficiency flow board",
            description="能效看板 2.0（flow efficiency）：净流入 / 总工作量 / 在制工作项 / "
                        "本周完成 / 超龄未关 / 周吞吐与累计积压 / 周期时间，单请求一次返回。"
                        "口径见 docs/weekly-10/efficiency-board-redesign-2026-11-09.md。")
def get_efficiency_flow_board(repo: str = "", weeks: int = 12,
                              age_threshold_days: int = 7,
                              group_by: str = "all",
                              user: dict = Depends(require_org_member)):
    from src.kernel.repo_key import to_repo_key
    from src.kernel.session_manager import db, db_lock
    from src.domains.insight.observability.efficiency import build_board

    repo_keys = []
    repo_key_out = ""
    if repo and repo.strip():
        _base = repo.split(":", 1)[1] if ":" in repo else repo
        repo_keys = repo_key_candidates(_base)
        _prov_in = repo.split(":", 1)[0] if ":" in repo else ""
        repo_key_out = to_repo_key(_base, provider=_prov_in) if _prov_in else to_repo_key(_base)

    if not repo_keys:
        return build_board(None, [], repo_label="", weeks=weeks,
                           age_threshold_days=age_threshold_days,
                           delivery_group="all")

    from src.api.deps import check_repo_access
    check_repo_access(user, repo_key_out)

    try:
        _weeks = max(4, min(int(weeks or 12), 26))
    except (TypeError, ValueError):
        _weeks = 12
    try:
        _threshold = max(1, min(int(age_threshold_days or 7), 90))
    except (TypeError, ValueError):
        _threshold = 7
    _group = (group_by or "all").strip().lower()
    if _group not in ("all", "completed", "failed", "cancelled"):
        _group = "all"

    try:
        with db_lock:
            return build_board(db.cursor(), repo_keys, repo_label=repo_key_out,
                               weeks=_weeks, age_threshold_days=_threshold,
                               bot_names=_efficiency_bot_usernames(),
                               delivery_group=_group)
    except Exception as e:
        log.error(f"Dashboard efficiency board failed: {e}", exc_info=True)
        return {
            "repo": repo_key_out, "empty": True, "error": "aggregation_failed",
            "summary": {}, "net_flow": {}, "throughput": {},
            "aging": {}, "cycle_time": {},
        }

def _eff_repo_keys(repo: str):
    from src.kernel.repo_key import to_repo_key
    if not (repo and repo.strip()):
        return [], ""
    base = repo.split(":", 1)[1] if ":" in repo else repo
    _prov_in2 = base.split(":", 1)[0] if ":" in base else ""
    return repo_key_candidates(base), (to_repo_key(base.split(":", 1)[-1], provider=_prov_in2)
                                      if _prov_in2 else to_repo_key(base))

@router.get("/efficiency/daily", operation_id="dashboard_efficiency_daily",
            summary="Efficiency board daily drill-down",
            description="某周按天拆解（新建/关闭/当日累计积压）：④本周完成、⑥周吞吐的点击下钻。"
                        "week 为空取当前周；与看板同源回算，周值 = 该周 7 天之和。")
def get_efficiency_daily(repo: str = "", week: str = "",
                         user: dict = Depends(require_org_member)):
    from datetime import datetime as _dt
    from src.kernel.session_manager import db, db_lock
    from src.domains.insight.observability.efficiency import (build_daily, parse_week_label,
                                              _fetch_issue_rows, iso_week_label)

    repo_keys, repo_key_out = _eff_repo_keys(repo)
    if not repo_keys:
        return {"repo": "", "empty": True, "message": "no_repo_selected", "days": []}
    from src.api.deps import check_repo_access
    check_repo_access(user, repo_key_out)

    monday = parse_week_label(week) or parse_week_label(iso_week_label(_dt.now()))
    if monday is None:
        return {"repo": repo_key_out, "empty": True, "error": "invalid_week", "days": []}
    try:
        with db_lock:
            out = build_daily(_fetch_issue_rows(db.cursor(), repo_keys), monday)
        out["repo"] = repo_key_out
        out["empty"] = False
        return out
    except Exception as e:
        log.warning(f"Dashboard efficiency daily failed: {e}")
        return {"repo": repo_key_out, "empty": True, "error": "aggregation_failed", "days": []}

@router.get("/efficiency/issues", operation_id="dashboard_efficiency_issues",
            summary="Efficiency board issue drill-down",
            description="某卡片某一行对应的 issue 列表（含场景）：超龄未关/周期时间/积压龄期的点击下钻。"
                        "kind=aging(按龄期桶) | overdue(超阈值) | cycle(按周期桶)；"
                        "limit/offset 分页，total 为全量条数。")
def get_efficiency_issues(repo: str = "", kind: str = "aging", bucket: str = "",
                          threshold_days: int = 7, limit: int = 20, offset: int = 0,
                          user: dict = Depends(require_org_member)):
    from src.kernel.session_manager import db, db_lock
    from src.domains.insight.observability.efficiency import build_issue_list

    repo_keys, repo_key_out = _eff_repo_keys(repo)
    if not repo_keys:
        return {"repo": "", "empty": True, "message": "no_repo_selected", "items": []}
    from src.api.deps import check_repo_access
    check_repo_access(user, repo_key_out)

    try:
        _threshold = max(1, min(int(threshold_days or 7), 90))
    except (TypeError, ValueError):
        _threshold = 7
    try:
        _limit = max(1, min(int(limit or 20), 200))
    except (TypeError, ValueError):
        _limit = 20
    try:
        _offset = max(0, int(offset or 0))
    except (TypeError, ValueError):
        _offset = 0
    try:
        with db_lock:
            out = build_issue_list(db.cursor(), repo_keys, kind=(kind or "aging"),
                                   bucket=bucket or "", threshold_days=_threshold,
                                   limit=_limit, offset=_offset)
        out["repo"] = repo_key_out
        return out
    except Exception as e:
        log.warning(f"Dashboard efficiency issues failed: {e}")
        return {"repo": repo_key_out, "items": [], "total": 0, "empty": True,
                "error": "aggregation_failed"}

def _metrics_age_seconds(last_seen_at) -> int | None:
    raw = str(last_seen_at or "").strip()
    if not raw:
        return None
    try:
        from datetime import datetime as _dt, timezone as _tz
        d = _dt.fromisoformat(raw.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=_tz.utc)
        return max(0, int((_dt.now(_tz.utc) - d).total_seconds()))
    except Exception:
        return None


_SPEC_RE = None


def _spec_cpu_mem(spec) -> tuple[int | None, int | None]:
    global _SPEC_RE
    if _SPEC_RE is None:
        import re
        _SPEC_RE = re.compile(r"^\s*(\d+)\s*C\s*(\d+(?:\.\d+)?)\s*G\s*$", re.I)
    m = _SPEC_RE.match(str(spec or ""))
    if not m:
        return None, None
    try:
        cores = int(m.group(1)) or None
        mem_gb = float(m.group(2))
    except Exception:
        return None, None
    if not mem_gb or mem_gb <= 0:
        return cores, None
    return cores, int(round(mem_gb * 1024))


@router.get("/ops/overview", operation_id="dashboard_ops_overview", summary="Ops overview", description="Real-time ops overview: task queue depth, running count, stuck detection and runtime online status. Task aggregates follow the caller scope reported in `scope`: `kind=org` when filtered by org_id, `kind=global` for platform-wide callers (platform admin with no org/repo filter), or `kind=personal` when restricted to the caller's visible repositories (`visible_repo_scoped`/`visible_repo_count`); `repo_filtered` marks an explicit repo narrowing.")
def get_ops_overview(repo: str = "", user: dict = Depends(require_org_member)):
    repo, _is_admin = _ops_repo_scope(user, repo)
    from src.kernel.session_manager import db, db_lock
    from src.domains.runtime.public import derive_runtime_health
    from datetime import datetime, timezone, timedelta
    import time as _time

    now_ts = _time.time()
    now_iso = datetime.now(timezone.utc).isoformat()

    _repo_keys = _ops_repo_keys(user, repo, _is_admin)
    repo_key = _repo_keys[0] if repo and _repo_keys else ""
    _repo_params = _repo_keys
    stuck_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=_stuck_minutes())).isoformat()
    from src.kernel.config import get_task_no_progress_threshold_minutes as _npg
    progress_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=_npg())).isoformat()

    from src.domains.mgmt.public import is_org_personal
    _org_id = user.get("org_id", 0)
    _is_personal_org = is_org_personal(_org_id) if _org_id else True
    _filter_org_id = 0 if _is_personal_org else _org_id
    _scope_org_scoped = bool(_filter_org_id)
    _scope_repo_filtered = bool(repo)
    _scope_visible_scoped = bool(_repo_params) and not _is_admin and not repo
    _scope_visible_repo_count = len([k for k in _repo_params
                                     if k and k != "__no_visible_repo__"]) if _scope_visible_scoped else None
    if _scope_org_scoped:
        _scope_kind = "org"
    elif _is_admin and not repo and not _repo_params:
        _scope_kind = "global"
    else:
        _scope_kind = "personal"

    _task_org_filter = ""
    _task_org_params = []
    if _filter_org_id:
        _task_org_filter = " AND org_id=?"
        _task_org_params = [_filter_org_id]

    _degraded: list[str] = []

    def _note(_section: str, _exc: Exception) -> None:
        if _section not in _degraded:
            _degraded.append(_section)
        try:
            import logging as _logging

            _logging.getLogger("devops-bot").warning(
                "ops/overview section %s degraded to empty: %s: %s",
                _section, type(_exc).__name__, _exc)
        except Exception:
            pass


    _uname = user.get("username") or ""
    _stale_cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    _probe_results = get_probe_results()

    _task_status_rows: list = []
    _issue_status_rows: list = []
    _stuck_rows: list = []
    _failed_rows: list = []
    _task_by_source_rows: list = []
    _worker_rows: list = []
    _local_rts: list = []
    _running_count_rows: list = []
    _avg_duration_rows: list = []
    _runtime_rows: list = []
    _today_rows: list = []

    # Read-only endpoint: do NOT hold the global db_lock. Holding it while
    # aggregating agent_tasks starved every other API request behind the 2s lock
    # budget (503 db_lock_acquire_timeout). Without db_lock held, the runtime
    # helpers below use dedicated read cursors (_any_cursor -> read_cursor_for).

    try:
        _task_status_rows = list(_rt_dash.dashboard_task_status_counts(
            _repo_params, _filter_org_id))
    except Exception as _e:
        _note("tasks", _e)
    try:
        _issue_status_rows = list(_rt_dash.dashboard_issue_latest_status_counts(
            _repo_params, _filter_org_id))
    except Exception as _e:
        _note("tasks", _e)
    try:
        _stuck_rows = list(_rt_dash.dashboard_stuck_tasks(
            stuck_cutoff, _repo_params, _filter_org_id,
            progress_cutoff=progress_cutoff))
    except Exception as _e:
        _note("tasks", _e)
    try:
        _failed_rows = list(_rt_dash.dashboard_failed_tasks(
            _repo_params, _filter_org_id))
    except Exception as _e:
        _note("tasks", _e)
    try:
        _task_by_source_rows = list(_rt_dash.dashboard_task_by_source(
            _repo_params, _filter_org_id))
    except Exception as _e:
        _note("tasks", _e)
    try:
        _worker_rows = list(_rt_dash.dashboard_worker_rows(
            _stale_cutoff, _filter_org_id, _uname, repo_key, repo))
    except Exception as _e:
        _note("workers", _e)
    try:
        _local_rts = list(_rt_dash.dashboard_local_runtimes(_filter_org_id))
    except Exception as _e:
        _note("workers", _e)
    try:
        _running_count_rows = list(_rt_dash.dashboard_running_counts(_filter_org_id, _repo_params))
    except Exception as _e:
        _note("runtimes", _e)
    try:
        _avg_duration_rows = list(_rt_dash.dashboard_avg_durations(_filter_org_id, _repo_params))
    except Exception as _e:
        _note("runtimes", _e)
    try:
        _runtime_rows = list(_rt_dash.dashboard_runtime_rows(
            _filter_org_id, _uname, repo, _repo_params))
    except Exception as _e:
        _note("runtimes", _e)
    try:
        _today_rows = list(_rt_dash.dashboard_today_status_counts(
            today_prefix, _repo_params, _filter_org_id))
    except Exception as _e:
        _note("tasks", _e)

    task_status_counts = {"queued": 0, "dispatched": 0, "running": 0,
                          "completed": 0, "failed": 0, "blocked": 0,
                          "cancelled": 0}
    try:
        for status, count in _task_status_rows:
            if status in task_status_counts:
                task_status_counts[status] = count
    except Exception as _e:
        _note("tasks", _e)

    issue_stats = {"total": 0, "completed": 0, "in_progress": 0,
                   "failed": 0, "blocked": 0}
    try:
        _issue_status_map = {}
        for status, count in _issue_status_rows:
            _issue_status_map[status] = count
        issue_stats["total"] = sum(_issue_status_map.values())
        issue_stats["completed"] = _issue_status_map.get("completed", 0)
        issue_stats["blocked"] = _issue_status_map.get("blocked", 0)
        issue_stats["failed"] = (_issue_status_map.get("failed", 0) +
                                 issue_stats["blocked"])
        issue_stats["in_progress"] = (_issue_status_map.get("running", 0) +
                                      _issue_status_map.get("dispatched", 0) +
                                      _issue_status_map.get("queued", 0))
    except Exception as _e:
        _note("tasks", _e)

    in_progress = task_status_counts["dispatched"] + task_status_counts["running"]

    stuck_tasks = []
    try:
        for r in _stuck_rows:
            stuck_tasks.append({
                "id": r[0], "agent_type": r[1] or "", "runtime_id": r[2],
                "started_at": normalize_event_time(r[3]), "repo_key": r[4] or "",
                "issue_id": r[5] or "", "event_seq": r[6] or 0,
            })
    except Exception as _e:
        _note("tasks", _e)

    failed_tasks = []
    try:
        for r in _failed_rows:
            import json as _json
            _errors = []
            try:
                _errors = _json.loads(r[10]) if r[10] else []
            except Exception:
                _errors = [r[10]] if r[10] else []
            _errors = _resolve_error_messages(_errors[:3])
            _failure_info = parse_failure_info(r[11]) if len(r) > 11 else {}
            failed_tasks.append({
                "id": r[0], "agent_type": r[1] or "", "runtime_id": r[2],
                "started_at": normalize_event_time(r[3]), "completed_at": normalize_event_time(r[4]),
                "repo_key": r[5] or "", "issue_id": r[6] or "", "event_seq": r[7] or 0,
                "result_text": (r[8] or "")[:200],
                "exit_code": r[9],
                "errors": _errors,
                "failure_info": _failure_info,
            })
    except Exception as _e:
        _note("tasks", _e)

    error_code_counts = {}
    try:
        for _t in failed_tasks:
            for _err in (_t.get("errors") or []):
                if isinstance(_err, dict) and _err.get("error_code"):
                    _code = str(_err["error_code"])
                    error_code_counts[_code] = error_code_counts.get(_code, 0) + 1
    except Exception as _e:
        _note("tasks", _e)

    task_by_source = {}
    try:
        for atype, status, count in _task_by_source_rows:
            key = atype or "unknown"
            if key not in task_by_source:
                task_by_source[key] = {"queued": 0, "running": 0}
            if status == "queued":
                task_by_source[key]["queued"] += count
            elif status in ("dispatched", "running"):
                task_by_source[key]["running"] += count
    except Exception as _e:
        _note("tasks", _e)

    _local_cpu = _local_mem = _local_disk = _local_tmp = 0.0
    _local_bw_pct = 0.0
    _local_bw_mbps = 0.0
    _local_load = ""
    _ps = None
    try:
        import psutil as _ps
        _local_cpu = _ps.cpu_percent(interval=None)
        _local_bw_pct, _local_bw_mbps = _local_bandwidth()
        try:
            with open("/proc/meminfo") as _mf:
                _mi = {}
                for _line in _mf:
                    _p = _line.split(":")
                    if len(_p) == 2:
                        _mi[_p[0]] = int(_p[1].strip().split()[0]) * 1024
                _total = _mi["MemTotal"]
                _free = _mi.get("MemFree", 0)
                _buffers = _mi.get("Buffers", 0)
                _cached = _mi.get("Cached", 0)
                _used = _total - _free - _buffers - _cached
                if _total > 0:
                    _local_mem = round(_used / _total * 100, 1)
                else:
                    _local_mem = _ps.virtual_memory().percent
        except Exception:
            _local_mem = _ps.virtual_memory().percent
        _local_disk = _ps.disk_usage("/").percent
        try:
            _local_tmp = _ps.disk_usage("/tmp").percent
        except Exception:
            _local_tmp = 0.0
        _local_load = ",".join(f"{x:.2f}" for x in _ps.getloadavg())
    except Exception as _e:
        _note("workers", _e)

    worker_list = []
    worker_online = 0
    worker_total = 0

    try:
        for w in _worker_rows:
            _row = tuple(w)
            (wid, wname, wdevice, wstatus, wlast_seen, wip, wcpu, wmem,
             wdisk, wtmp, wbw, wbm, wload, wowner) = _row[:14]
            wspec = _row[14] if len(_row) > 14 else ""
            worker_total += 1
            w_health = derive_runtime_health(wstatus or "offline", wlast_seen, now_ts)
            w_online = w_health == "online"
            if w_online:
                worker_online += 1
            _cores, _mem_total_mb = _spec_cpu_mem(wspec)
            _mem_used_mb = None
            if _mem_total_mb and wmem:
                _mem_used_mb = int(round(_mem_total_mb * float(wmem) / 100.0))
            _m_age = _metrics_age_seconds(wlast_seen)
            worker_list.append({
                "id": wid, "name": wname or "", "device_name": wdevice or "",
                "status": wstatus or "offline", "health": w_health,
                "metrics_age_seconds": _m_age,
                "metrics_stale": w_health != "online",
                "last_seen_at": normalize_event_time(wlast_seen), "last_ip": wip or "",
                "cpu_percent": wcpu or 0, "memory_percent": wmem or 0,
                "disk_percent": wdisk or 0, "tmp_percent": wtmp or 0,
                "bandwidth_percent": wbw or 0,
                "bandwidth_mbps": wbm or 0,
                "cpu_cores": _cores, "memory_total_mb": _mem_total_mb,
                "memory_used_mb": _mem_used_mb,
                "spec": wspec or "",
                "load_avg": wload or "",
                "owner_name": wowner or "",
            })
    except Exception as _e:
        _note("workers", _e)

    try:
        _local_hostname = ""
        try:
            _local_hostname = engine_host()
        except Exception:
            pass
        if _local_rts:
            _has_local_worker = any(w.get("device_name") == (_local_hostname or "本机直连") for w in worker_list)
            if not _has_local_worker:
                _lc_cores = None
                _lc_mem_total = None
                try:
                    _lc_cores = _ps.cpu_count() or None
                    _lc_mem_total = int(_ps.virtual_memory().total // (1024 * 1024)) or None
                except Exception:
                    pass
                worker_list.append({
                    "id": 0, "name": _local_hostname or "本机直连",
                    "device_name": _local_hostname or "本机直连",
                    "status": "online", "health": "online",
                    "metrics_age_seconds": 0, "metrics_stale": False,
                    "last_seen_at": "", "last_ip": "127.0.0.1",
                    "cpu_percent": _local_cpu, "memory_percent": _local_mem,
                    "disk_percent": _local_disk, "tmp_percent": _local_tmp,
                    "bandwidth_percent": _local_bw_pct,
                    "bandwidth_mbps": _local_bw_mbps,
                    "cpu_cores": _lc_cores, "memory_total_mb": _lc_mem_total,
                    "memory_used_mb": (
                        int(round(_lc_mem_total * float(_local_mem) / 100.0))
                        if (_lc_mem_total and _local_mem) else None),
                    "spec": "",
                    "load_avg": _local_load, "owner_name": "",
                })
                worker_total += 1
                worker_online += 1
            else:
                _g_cores = None
                _g_mem_total = None
                try:
                    _g_cores = _ps.cpu_count() or None
                    _g_mem_total = int(_ps.virtual_memory().total // (1024 * 1024)) or None
                except Exception:
                    pass
                for w in worker_list:
                    if w.get("device_name") == (_local_hostname or "本机直连"):
                        w["cpu_percent"] = _local_cpu
                        w["memory_percent"] = _local_mem
                        w["disk_percent"] = _local_disk
                        w["tmp_percent"] = _local_tmp
                        w["bandwidth_percent"] = _local_bw_pct
                        w["bandwidth_mbps"] = _local_bw_mbps
                        w["metrics_age_seconds"] = 0
                        w["metrics_stale"] = False
                        if _g_cores:
                            w["cpu_cores"] = _g_cores
                        if _g_mem_total:
                            w["memory_total_mb"] = _g_mem_total
                            w["memory_used_mb"] = (
                                int(round(_g_mem_total * float(_local_mem) / 100.0))
                                if _local_mem else None)
                        w["load_avg"] = _local_load
                        break
    except Exception as _e:
        _note("workers", _e)

    runtimes_online = 0
    runtimes_total = 0
    runtime_by_mode = {"local": 0, "remote": 0, "unknown": 0}
    runtime_list = []
    _running_counts = {}
    try:
        for row in _running_count_rows:
            _running_counts[row[0]] = row[1]
    except Exception as _e:
        _note("runtimes", _e)
    _avg_durations = {}
    try:
        for row in _avg_duration_rows:
            _avg_durations[row[0]] = round(row[1] or 0, 1) if row[1] else 0
    except Exception as _e:
        _note("runtimes", _e)
    try:
        for r in _runtime_rows:
            rid, rname, cid, rstatus, rlast_seen, rprovider, rhealthy, rbusy, rmax, rver, rc_name, rdev, rcred_status, cred_pk, rhost, rprobe_status, rprobe_latency, rprobe_last, rprobe_error, _rt_org_id, rinstalled, rprobe_reason = r
            if (cid or 0) > 0 and (rcred_status == 'revoked' or cred_pk is None):
                continue
            if (cid or 0) > 0:
                if not rlast_seen:
                    continue
                try:
                    _seen_ts = datetime.fromisoformat(rlast_seen.replace('Z', '+00:00')).timestamp() if rlast_seen else 0
                except Exception:
                    _seen_ts = 0
                if _seen_ts and (now_ts - _seen_ts) > 7 * 86400:
                    continue
            base_health = derive_runtime_health(rstatus or "offline", rlast_seen, now_ts)
            mode = "remote" if (cid or 0) > 0 else "local"
            if (cid or 0) == 0:
                _probe = _probe_results.get(rname or "", {})
            else:
                _probe = {
                    "status": rprobe_status or "pending",
                    "latency": rprobe_latency or 0,
                    "last_probe": rprobe_last or "",
                    "error": rprobe_error or "",
                    "reason": rprobe_reason or "",
                }
            try:
                _probe_blocked = bool(_rt_dash.probe_blocks_backend(
                    rname, _probe.get("status"), _probe.get("error", "")))
            except Exception as _e:
                _probe_blocked = False
                log.warning(f"ops/overview probe gate failed for {rname}: {_e}")
            _installed = True if rinstalled is None else bool(rinstalled)
            available = (not _probe_blocked) and bool(_rt_dash.engine_claimable_ok(
                cid or 0, rstatus, rhealthy, _installed, rlast_seen))
            running = _running_counts.get(rid, 0)
            max_conc = rmax or 0
            if not available:
                health = "offline" if (mode == "local" or base_health == "online") else base_health
            elif running == 0:
                health = "idle"
            elif running < max_conc:
                health = "normal"
            elif running < max_conc * 2:
                health = "busy"
            else:
                health = "overload"
            if (cid or 0) == 0:
                _dev_name = rhost or "本机直连"
            else:
                _dev_name = (rc_name or "").strip()
            from src.domains.runtime.public import to_display as _td
            runtime_list.append({
                "id": rid, "name": _td(rname or ""), "status": "online" if available else "offline",
                "health": health, "mode": mode,
                "provider": rprovider or "", "last_seen_at": normalize_event_time(rlast_seen),
                "healthy": bool(rhealthy), "busy_slots": rbusy or 0, "max_concurrent": max_conc,
                "running": running, "avg_duration": _avg_durations.get(rid, 0),
                "version": rver or "", "device_name": _dev_name,
                "probe_status": _probe.get("status", "pending"),
                "probe_latency": _probe.get("latency", 0),
                "probe_last": _probe.get("last_probe", ""),
                "probe_error": _probe.get("error", ""),
                "probe_reason": _probe.get("reason", ""),
            })
    except Exception as _e:
        _note("runtimes", _e)

    _runtime_ids = [r["id"] for r in runtime_list]
    _health_map = {}
    if _runtime_ids:
        try:
            _health_map = _rt_dash.get_health_scores(
                _runtime_ids, force_refresh=False, allow_compute=False) or {}
        except Exception as _e:
            _health_map = {}
            _note("health_score", _e)
    _health_missing = False
    for _rt in runtime_list:
        _hd = _health_map.get(_rt.get("id"))
        if _hd:
            _rt["health_score"] = _hd.get("health_score")
            _rt["health_consecutive_failures"] = _hd.get("consecutive_failures", 0)
            _rt["health_heartbeat_alive"] = _hd.get("heartbeat_alive")
        else:
            _rt["health_score"] = None
            _health_missing = True
    if _health_missing and "health_score" not in _degraded:
        _degraded.append("health_score")

    runtimes_total = len(runtime_list)
    runtimes_online = sum(1 for _rt in runtime_list if _rt.get("status") == "online")
    for _rt in runtime_list:
        if _rt.get("status") == "online":
            _m = _rt.get("mode") or "unknown"
            runtime_by_mode[_m] = runtime_by_mode.get(_m, 0) + 1

    today_stats = {"created": 0, "completed": 0, "failed": 0, "blocked": 0}
    try:
        for status, count in _today_rows:
            if status in today_stats:
                today_stats[status] = count
    except Exception as _e:
        _note("tasks", _e)

    return {
        "timestamp": now_iso,
        "scope": {"kind": _scope_kind,
                  "org_scoped": _scope_org_scoped,
                  "repo_filtered": _scope_repo_filtered,
                  "visible_repo_scoped": _scope_visible_scoped,
                  "visible_repo_count": _scope_visible_repo_count},
        "tasks": {
            "status_counts": task_status_counts,
            "issue_stats": issue_stats,
            "in_progress": in_progress,
            "stuck_count": len(stuck_tasks),
            "stuck_tasks": stuck_tasks,
            "failed_tasks": failed_tasks,
            "error_code_counts": error_code_counts,
            "by_source": task_by_source,
            "today": today_stats,
        },
        "runtimes": {
            "total": runtimes_total,
            "online": runtimes_online,
            "offline": runtimes_total - runtimes_online,
            "by_mode": runtime_by_mode,
            "list": runtime_list,
        },
        "workers": {
            "total": worker_total,
            "online": worker_online,
            "offline": worker_total - worker_online,
            "list": worker_list,
        },
        "degraded": list(_degraded),
    }


@router.get("/ops/probe-now", operation_id="dashboard_ops_probe_now")
def probe_engines_now(user: dict = Depends(require_admin)):
    from src.domains.insight.observability.engine_probe import get_probe_results, _last_probe_time
    import time, threading
    now = time.time()
    last = _last_probe_time if _last_probe_time else 0
    if now - last < 300:
        return {"status": "throttled", "wait": int(300 - (now - last)), "results": get_probe_results()}
    def _bg_probe():
        try:
            from src.domains.insight.observability.engine_probe import probe_all_now
            probe_all_now()
        except Exception as e:
            import logging
            logging.getLogger("devops-bot").warning(f"bg probe error: {e}")
    threading.Thread(target=_bg_probe, daemon=True).start()
    return {"status": "accepted", "results": get_probe_results()}

@router.get("/ops/error-logs/sources", operation_id="dashboard_ops_error_log_sources")
def get_error_log_sources(user: dict = Depends(require_admin)):
    import os as _os, glob as _glob2
    from src.kernel.config import LOG_DIR
    from src.kernel.session_manager import db, db_lock

    sources = [{"source": "主控", "id": 0}]
    _worker_dir = _os.path.join(LOG_DIR, "workers")
    for _wf in sorted(_glob2.glob(_os.path.join(_worker_dir, "*.log"))):
        _cred_id = _os.path.splitext(_os.path.basename(_wf))[0]
        _wname = f"worker-{_cred_id}"
        try:
            with db_lock:
                c = db.cursor()
                row = _rt_dash.dashboard_credential_name_device(_cred_id)
                if row:
                    _wname = row[1] or row[0] or _wname
        except Exception:
            pass
        sources.append({"source": _wname, "id": int(_cred_id) if _cred_id.isdigit() else 0})
    return {"sources": sources}


_ERRLOG_COLLECT_MAX = 5000
_ERRLOG_MAX_GROUPS = 200

_ERRLOG_TS_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
_ERRLOG_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_ERRLOG_HEX_RE = re.compile(r"\b[0-9a-f]{7,64}\b", re.IGNORECASE)
_ERRLOG_NUM_RE = re.compile(r"\d+")


def _errlog_fingerprint(message: str) -> str:
    """消息 → 12 位指纹：把时间戳/UUID/十六进制/数字折叠成占位符后取模板 sha1。

    这些正是同一条消息逐次变化的部分（时间戳、task id 后缀、请求 id），折叠后同一
    洪泛源落到同一个组键；纯数字折叠同时覆盖计数类文案里的计数上升。
    """
    tpl = _ERRLOG_TS_RE.sub("<ts>", message or "")
    tpl = _ERRLOG_UUID_RE.sub("<uuid>", tpl)
    tpl = _ERRLOG_HEX_RE.sub("<hex>", tpl)
    tpl = _ERRLOG_NUM_RE.sub("<n>", tpl)
    tpl = " ".join(tpl.lower().split())
    return hashlib.sha1(tpl.encode("utf-8", "replace")).hexdigest()[:12]


_ERRLOG_NS_RE = re.compile(r"(\.\d{6})\d+")
_ERRLOG_OFFSET_RE = re.compile(r"^(.*[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?)([+-]\d{2})(\d{2})$")


def _errlog_ts_epoch(ts):
    """ts 文本 → 可比较的 UTC 秒值；无时区的按本机时区解释，解析失败返回 None。"""
    from datetime import datetime
    s = str(ts or "").strip()
    if not s:
        return None
    if s[-1] in ("Z", "z"):
        s = s[:-1] + "+00:00"
    s = s.replace(",", ".")
    s = _ERRLOG_NS_RE.sub(r"\1", s)
    s = _ERRLOG_OFFSET_RE.sub(r"\1\2:\3", s)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return dt.timestamp()


def _errlog_ts_sort_value(entry):
    epoch = _errlog_ts_epoch(entry.get("ts"))
    return epoch if epoch is not None else float("-inf")


def _iter_lines_reverse(f, block_size=65536):
    """从文件尾部倒序产出原始行，不整文件读入。"""
    import os
    f.seek(0, os.SEEK_END)
    pos = f.tell()
    buf = b""
    while pos > 0:
        size = min(block_size, pos)
        pos -= size
        f.seek(pos)
        buf = f.read(size) + buf
        parts = buf.split(b"\n")
        buf = parts[0]
        for line in reversed(parts[1:]):
            yield line
    if buf:
        yield buf


def _group_error_log_entries(entries: list) -> list:
    """同指纹条目合并成一行，保持首次出现顺序。

    样例取组内第一条被解析到的条目（尾部倒序读，即最新那条），原有字段一律不改；
    只有确实被折叠过（count>1）的组才追加 count/first_ts/last_ts，非重复告警的响应
    与分组前逐字段一致。组数达 ``_ERRLOG_MAX_GROUPS`` 后不再建组，后续条目原样透传——
    封顶限的是分组状态，不是告警条数；丢条目会让面板重新读不到真实告警。
    """
    groups: dict[tuple, dict] = {}
    sequence: list = []
    for entry in entries:
        key = (entry.get("source", ""), entry.get("level", ""),
               _errlog_fingerprint(entry.get("message", "")))
        group = groups.get(key)
        ts = str(entry.get("ts") or "")
        cur_epoch = _errlog_ts_epoch(ts)
        if group is None:
            if len(groups) >= _ERRLOG_MAX_GROUPS:
                sequence.append(entry)
                continue
            groups[key] = {"entry": entry, "count": 1, "first_ts": ts, "last_ts": ts,
                           "first_epoch": cur_epoch, "last_epoch": cur_epoch}
            sequence.append(key)
            continue
        group["count"] += 1
        if cur_epoch is not None:
            if group["first_epoch"] is None or cur_epoch < group["first_epoch"]:
                group["first_epoch"] = cur_epoch
                group["first_ts"] = ts
            if group["last_epoch"] is None or cur_epoch > group["last_epoch"]:
                group["last_epoch"] = cur_epoch
                group["last_ts"] = ts
    grouped = []
    for item in sequence:
        if isinstance(item, dict):
            grouped.append(item)
            continue
        group = groups[item]
        entry = group["entry"]
        if group["count"] > 1:
            entry = dict(entry)
            entry["count"] = group["count"]
            entry["first_ts"] = group["first_ts"]
            entry["last_ts"] = group["last_ts"]
        grouped.append(entry)
    return grouped

@router.get("/ops/error-logs", operation_id="dashboard_ops_error_logs")
async def get_error_logs(limit: int = 100, level: str = "", repo: str = "", user_id: str = "", source: str = "", user: dict = Depends(require_admin)):
    import asyncio
    return await asyncio.to_thread(
        _collect_error_logs, limit=limit, level=level, repo=repo,
        user_id=user_id, source=source)


def _collect_error_logs(limit: int = 100, level: str = "", repo: str = "", user_id: str = "", source: str = ""):
    import os, json as _json, glob as _glob, re as _re
    from src.kernel.config import LOG_DIR

    allowed_levels = {"ERROR", "WARNING"}
    _level_q = (level or "").strip().upper()
    if _level_q == "WARN":
        _level_q = "WARNING"
    if _level_q in allowed_levels:
        allowed_levels = {_level_q}

    _repo_filter = ""
    _repo_filter_list = []
    _base = ""
    if repo:
        _base = repo.split(":", 1)[1] if ":" in repo else repo
        _repo_filter_list = repo_key_candidates(_base)
        _repo_filter = _repo_filter_list[0]

    sources = []
    warnings = []
    collected = []
    files_read = []

    _re_json = _re.compile(r'^\s*\{.*\}\s*$')
    _re_text = _re.compile(
        r'(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}[.\dZ]*)\s*[-_]\s*'
        r'(ERROR|WARNING|WARN)\s*[-_]\s*'
        r'(\S+)\s*[-_]\s*(.*)',
        _re.IGNORECASE
    )
    _re_simple = _re.compile(r'^(ERROR|WARNING|WARN)[:\s]+(.+)', _re.IGNORECASE)

    def _match_repo(entry):
        if not _repo_filter_list:
            return True
        entry_repo = entry.get("repo_key", "")
        if entry_repo:
            return entry_repo in _repo_filter_list
        msg = entry.get("message", "")
        repo_short = _base
        if repo_short in msg:
            return True
        import re as _re2
        _repo_pattern = _re2.compile(r'\b([a-zA-Z0-9_-]+)/([a-zA-Z0-9_.-]+)\b')
        for m in _repo_pattern.finditer(msg):
            candidate = f"{m.group(1)}/{m.group(2)}"
            if candidate != repo_short and not m.group(1).startswith("api"):
                return False
        return True

    def _match_user(entry):
        if not user_id:
            return True
        entry_uid = str(entry.get("user_id", ""))
        if entry_uid and entry_uid == str(user_id):
            return True
        return False

    def _is_http_noise(entry):
        msg = entry.get("message", "")
        path = entry.get("path", "")
        status = entry.get("status")
        if status == 401 or "status=401" in msg:
            if "/api/runtime/" in path or "/api/runtime/" in msg:
                return False
            return True
        if status in (403, 404) or "status=403" in msg or "status=404" in msg:
            return True
        return False

    def _norm_level(raw):
        lvl = str(raw or "").strip().upper()
        if lvl == "WARN":
            lvl = "WARNING"
        return lvl

    def _normalize_entry(entry, default_source):
        if not isinstance(entry, dict):
            return None
        e = dict(entry)
        e["level"] = _norm_level(e.get("level", ""))
        if "source" not in e:
            e["source"] = e.get("worker_name") or default_source
        return e

    def _parse_json_line(line, default_source):
        try:
            parsed = _json.loads(line)
        except (_json.JSONDecodeError, ValueError):
            return None
        return _normalize_entry(parsed, default_source)

    def _parse_text_line(line, default_source):
        if _re_json.match(line):
            return _parse_json_line(line, default_source)
        m = _re_text.match(line)
        if m:
            return {"ts": m.group(1), "level": _norm_level(m.group(2)),
                    "component": m.group(3), "request_id": "-",
                    "message": m.group(4)[:500], "source": default_source}
        m2 = _re_simple.match(line)
        if m2:
            return {"ts": "", "level": _norm_level(m2.group(1)), "component": "",
                    "request_id": "-", "message": m2.group(2)[:500],
                    "source": default_source}
        return None

    def _read_source(filepath, kind):
        meta = {"path": filepath, "kind": kind, "present": False, "readable": False,
                "entries_read": 0, "truncated": False}
        sources.append(meta)
        if not os.path.exists(filepath):
            warnings.append(f"日志来源缺失: {filepath}")
            return []
        meta["present"] = True
        files_read.append(filepath)
        out = []
        truncated = False
        try:
            with open(filepath, "rb") as f:
                for raw_line in _iter_lines_reverse(f):
                    line = raw_line.decode("utf-8", "replace").strip()
                    if not line:
                        continue
                    if kind == "json":
                        entry = _parse_json_line(line, "主控")
                    else:
                        entry = _parse_text_line(line, "主控")
                    if entry is None:
                        continue
                    if len(out) >= _ERRLOG_COLLECT_MAX:
                        truncated = True
                        break
                    out.append(entry)
        except Exception:
            warnings.append(f"日志来源不可读: {filepath}")
            return []
        meta["readable"] = True
        meta["entries_read"] = len(out)
        meta["truncated"] = truncated
        if truncated:
            warnings.append(f"日志来源触顶截断({_ERRLOG_COLLECT_MAX}): {filepath}")
        return out

    new_log = os.path.join(LOG_DIR, "devops-bot.log")
    collected.extend(_read_source(new_log, "json"))
    for rotated in sorted(_glob.glob(new_log + ".*"), reverse=True):
        collected.extend(_read_source(rotated, "json"))

    old_log_dir = os.path.dirname(LOG_DIR)
    old_log = os.path.join(old_log_dir, "devops-bot.log")
    collected.extend(_read_source(old_log, "text"))
    for rotated in sorted(_glob.glob(old_log + ".*"), reverse=True):
        collected.extend(_read_source(rotated, "text"))

    _worker_dir = os.path.join(LOG_DIR, "workers")
    for _wf in sorted(_glob.glob(os.path.join(_worker_dir, "*.log")), reverse=True):
        collected.extend(_read_source(_wf, "json"))

    filtered = []
    for e in collected:
        if e.get("level", "") not in allowed_levels:
            continue
        if not _match_repo(e) or not _match_user(e):
            continue
        if _is_http_noise(e):
            continue
        if source and e.get("source") != source and not (source == "主控" and e.get("source") == "主控"):
            continue
        filtered.append(e)

    with_ts = [e for e in filtered if str(e.get("ts") or "")]
    without_ts = [e for e in filtered if not str(e.get("ts") or "")]
    with_ts.sort(key=_errlog_ts_sort_value, reverse=True)
    entries = with_ts + without_ts

    raw_count = len(entries)
    entries = _group_error_log_entries(entries)[:limit]

    return {"entries": entries, "files": files_read, "count": len(entries),
            "raw_count": raw_count, "sources": sources, "warnings": warnings}

@router.get("/ops/timeline", operation_id="dashboard_ops_timeline")
async def get_ops_timeline(repo: str = "", user: dict = Depends(require_org_member)):
    repo, _is_admin = _ops_repo_scope(user, repo)
    import json as _json

    _repo_keys = _ops_repo_keys(user, repo, _is_admin)
    repo_key = _repo_keys[0] if repo and _repo_keys else ""

    from src.domains.runtime import public as runtime_public
    from src.kernel.system_trace_events import SYSTEM_TRACE_EVENT_TYPES

    _COLS_A = ("seq, event_type, issue_id, title, actor, agent_type, skill, status, "
               "duration, created_at, payload, repo_key")
    _trace_ph = ",".join("?" * len(SYSTEM_TRACE_EVENT_TYPES))
    _no_trace = f"event_type NOT IN ({_trace_ph})"
    if _repo_keys:
        _where_A = ("repo_key IN (" + ",".join("?" * len(_repo_keys)) +
                    f") AND issue_id IS NOT NULL AND issue_id <> '' AND {_no_trace}")
        _params_A = tuple(_repo_keys) + tuple(SYSTEM_TRACE_EVENT_TYPES)
    else:
        _where_A = f"issue_id IS NOT NULL AND issue_id <> '' AND {_no_trace}"
        _params_A = tuple(SYSTEM_TRACE_EVENT_TYPES)
    rows = runtime_public.query_events_any(_COLS_A, _where_A, _params_A, "created_at")

    task_map = {}
    runtime_map = {}
    for row in runtime_public.task_event_map():
        task_map[(row[0], row[1])] = row[2]
        runtime_map[(row[0], row[1])] = row[3] or 0

    from src.domains.runtime.public import instance_name as _inst_name
    _local_hostname = ""
    try:
        _local_hostname = engine_host()
    except Exception:
        pass
    rt_name_map = {}
    for r in runtime_public.runtime_device_map():
        _rid, _name, _cid, _dev, _host = r
        if (_cid or 0) == 0:
            _dev = _host or _local_hostname or ""
        rt_name_map[_rid] = _inst_name(_name, _dev, _cid)

    group = {}
    issue_repo = {}
    for row in rows:
        seq, event_type, issue_id, title, actor, agent_type, skill, status, duration, created_at, payload, ev_repo_key = row
        if issue_id not in group:
            group[issue_id] = []
            if ev_repo_key:
                issue_repo[issue_id] = ev_repo_key
        _rt_id = runtime_map.get((issue_id, seq), 0)
        group[issue_id].append({
            "seq": seq, "eventType": event_type, "agentType": agent_type or "",
            "skill": skill or "", "status": status or "",
            "duration": duration or 0, "createdAt": normalize_event_time(created_at),
            "actor": actor or "", "title": title or "",
            "taskId": task_map.get((issue_id, seq), ""),
            "engine": rt_name_map.get(_rt_id, "") if _rt_id else "",
            "_payload": payload or "",
        })

    issues = []
    for issue_id, evs in group.items():
        issue_title = ""
        for ev in evs:
            if ev["_payload"]:
                try:
                    attrs = _json.loads(ev["_payload"])
                    oa = attrs.get("object_attributes", {})
                    issue_title = oa.get("title", "")
                    if issue_title:
                        break
                except Exception:
                    pass
        for ev in evs:
            del ev["_payload"]
        issues.append({
            "issueId": issue_id, "title": issue_title,
            "repoKey": issue_repo.get(issue_id, repo_key),
            "eventCount": len(evs),
            "firstAt": evs[0]["createdAt"] if evs else "",
            "lastAt": evs[-1]["createdAt"] if evs else "",
            "events": evs,
        })

    return {"repoKey": repo_key, "issues": issues}

_A2A_PROBE_CACHE: dict = {"ts": 0.0, "payload": None}


@router.get("/ops/a2a-health", operation_id="dashboard_ops_a2a_health")
async def get_a2a_health(user: dict = Depends(require_admin)):
    import asyncio as _asyncio
    import time as _time
    import requests as _requests
    from src.domains.mgmt.public import get_server_base_url

    base_url = get_server_base_url()

    _cached = _A2A_PROBE_CACHE.get("payload")
    if _cached and (_time.time() - _A2A_PROBE_CACHE.get("ts", 0.0)) < 30:
        return _cached

    result = {
        "server_base_url": base_url,
        "reachable": False,
        "health_status": None,
        "latency_ms": None,
        "error": None,
        "recent_a2a": [],
    }

    try:
        def _probe():
            return _requests.get(base_url.rstrip("/") + "/health", timeout=2)

        t0 = _time.time()
        r = await _asyncio.to_thread(_probe)
        result["latency_ms"] = round((_time.time() - t0) * 1000)
        result["reachable"] = r.status_code == 200
        result["health_status"] = r.status_code
    except Exception as e:
        result["error"] = str(e)[:200]

    try:
        from src.domains.runtime import public as runtime_public

        _COLS_B = "seq, event_type, repo_key, issue_id, status, created_at, payload"
        _where_B = "(event_type LIKE ? OR event_type LIKE ?)"
        _params_B = ("%a2a%", "%A2A%")
        _rows_B = runtime_public.query_events_any(
            _COLS_B, _where_B, _params_B, "created_at DESC", 10)
        for row in _rows_B:
            result["recent_a2a"].append({
                "seq": row[0], "event_type": row[1] or "", "repo_key": row[2] or "",
                "issue_id": row[3] or "", "status": row[4] or "",
                "created_at": normalize_event_time(row[5]),
            })
    except Exception:
        pass

    _A2A_PROBE_CACHE["ts"] = _time.time()
    _A2A_PROBE_CACHE["payload"] = result
    return result

def _check_host_status(owner: str, repo: str, repo_key: str,
                       webhook_state: str | None = None,
                       detail: dict | None = None) -> str:
    from src.kernel.config import log as _log
    try:
        from src.domains.mgmt.public import get_host_detail, set_host_status, _get_managed_webhook_id
        webhook_id = _get_managed_webhook_id(repo_key)
        detail = detail if detail is not None else get_host_detail(repo_key)
        cur = detail.get("status", "")
        if cur in ("credential_expired", "credential_denied"):
            return cur
        if not webhook_id:
            if cur != "webhook_missing":
                set_host_status(repo_key, "webhook_missing", "create_webhook",
                                detail.get("error") or "webhook 未创建")
            return "webhook_missing"
        if cur == "webhook_pending":
            return cur
        if cur not in ("partial", "bot_missing"):
            _ws = webhook_state
            if _ws is None:
                from src.domains.mgmt.public import webhook_state as _webhook_state
                _ws = _webhook_state(repo_key)
            if _ws == "stale":
                if cur != "webhook_stale":
                    _log.info(f"Dashboard: webhook address drifted for {repo_key}")
                    set_host_status(repo_key, "webhook_stale", "configure_webhook_url",
                                    "webhook 地址已漂移（与实际注册地址不一致），需修复托管")
                return "webhook_stale"
        if cur == "partial":
            if _host_partial_stale(detail.get("updated_at", "")):
                step = detail.get("step", "") or ""
                kind = _host_partial_step_kind(step)
                if kind == "webhook":
                    _log.info(f"Dashboard: recover stale partial hosting for {repo_key} (step={step})")
                    set_host_status(repo_key, "")
                    return ""
                if kind == "token":
                    _log.info(f"Dashboard: stale partial needs user token for {repo_key} (step={step})")
                    return cur
                _log.info(f"Dashboard: stale partial -> bot_missing for {repo_key} (step={step or 'unknown'})")
                set_host_status(repo_key, "bot_missing", step or "verify_bot",
                                detail.get("error") or "bot 未确认加入")
                return "bot_missing"
            return cur
        if cur == "bot_missing":
            return cur
        if cur != "":
            set_host_status(repo_key, "")
        return ""
    except Exception as e:
        _log.warning(f"Dashboard: host status check failed: {e}")
        return ""


@router.get("/{owner}/{repo}", operation_id="dashboard_repo", summary="Repository dashboard", description="Repository-scoped dashboard panel data for the current user.")
def get_dashboard(owner: str, repo: str, user: dict = Depends(require_org_member)):
    from src.kernel.repo_key import to_repo_key, repo_key_candidates
    repo_key = to_repo_key(f"{owner}/{repo}")
    _owner_repo = f"{owner}/{repo}"
    _repo_keys = repo_key_candidates(_owner_repo)

    from src.domains.runtime.routes.issues import _enforce_session_repo_scope
    _enforce_session_repo_scope(user, _repo_keys)

    from src.api.deps import check_repo_access
    _access_repo = check_repo_access(user, repo_key)

    _rk_placeholders = ",".join("?" * len(_repo_keys))

    from src.domains.runtime import public as runtime_public

    recent_events = []
    agent_recent_events = {}
    all_types = ["vod", "issue", "coding", "qa", "sre"]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        _f_ev = pool.submit(runtime_public.dashboard_recent_events_any, _repo_keys, all_types, 2, 5)
        _f_sess = pool.submit(runtime_public.agent_sessions_with_runtime, _repo_keys)
        try:
            _ev_batch = _f_ev.result()
        except Exception as _e:
            log.warning(f"dashboard ops overview recent events failed repo={_owner_repo}: "
                        f"{type(_e).__name__}: {_e}")
            _ev_batch = None
        try:
            _sess_rows = _f_sess.result()
        except Exception as _e:
            log.warning(f"dashboard ops overview agent sessions failed repo={_owner_repo}: "
                        f"{type(_e).__name__}: {_e}")
            _sess_rows = []
    if _ev_batch:
        _rows_d1 = _ev_batch.get("overall") or []
        recent_events = [
            {"seq": r[0], "event_type": r[1], "agent_type": r[2] or "", "title": r[3] or r[1],
             "summary": r[4] or r[3] or r[1], "status": r[5], "created_at": normalize_event_time(r[6])}
            for r in _rows_d1
        ]
        _grouped: dict = {t: [] for t in all_types}
        for r in sorted(_ev_batch.get("by_type") or [], key=lambda x: x[0], reverse=True):
            at = r[2] or ""
            bucket = _grouped.setdefault(at, [])
            if len(bucket) >= 2:
                continue
            bucket.append({
                "seq": r[0], "event_type": r[1], "agent_type": at, "title": r[3] or r[1],
                "summary": r[4] or r[3] or r[1], "status": r[5],
                "created_at": normalize_event_time(r[6]),
            })
        for atype in all_types:
            agent_recent_events[atype] = _grouped.get(atype) or []
    else:
        for atype in all_types:
            agent_recent_events[atype] = []

    agent_sessions = []
    try:
        for r in (_sess_rows or []):
            _backend = r[1] or ""
            if _backend and r[5] not in ("", "active"):
                _backend = ""
            agent_sessions.append({
                "agent_type": r[0], "backend": _backend, "status": r[2], "last_active_at": normalize_event_time(r[3]),
                "enable": bool(r[4]) if r[4] is not None else True})
    except Exception:
        pass

    if not _ev_batch:
        agent_recent_events = {}
        try:
            for atype in ["vod", "issue", "coding", "qa", "sre"]:
                _rows_C = runtime_public.query_events_any(
                    "seq, event_type, agent_type, title, summary, status, created_at",
                    f"repo_key IN ({_rk_placeholders}) AND agent_type=?",
                    tuple(_repo_keys) + (atype,), "seq DESC", 2)
                agent_recent_events[atype] = [
                    {"seq": r[0], "event_type": r[1], "agent_type": r[2] or "", "title": r[3] or r[1],
                     "summary": r[4] or r[3] or r[1], "status": r[5], "created_at": normalize_event_time(r[6])}
                    for r in _rows_C
                ]
        except Exception:
            pass

    agent_types_present = {a["agent_type"] for a in agent_sessions}
    for atype in all_types:
        if atype not in agent_types_present:
            from src.api.session_store import get_agent_type_enable
            agent_sessions.append({
                "agent_type": atype,
                "backend": "",
                "status": "",
                "last_active_at": "",
                "enable": bool(get_agent_type_enable(atype)),
            })

    agent_event_counts = {}
    for ev in recent_events:
        at = ev["agent_type"]
        if at:
            agent_event_counts[at] = agent_event_counts.get(at, 0) + 1

    for atype in all_types:
        if atype not in agent_event_counts:
            agent_event_counts[atype] = 0

    role = "Member"
    _actual_repo_key = repo_key
    if _access_repo:
        _actual_repo_key = _access_repo.get("repo_key") or repo_key
        role = "Maintainer" if _access_repo.get("is_admin") else "Member"
    else:
        try:
            repos = _mgmt_dash.managed_repos_for_user(user["id"])
            for r in repos:
                if r["repo_owner"] == owner and r["repo_name"] == repo:
                    role = "Maintainer" if r.get("is_admin") else "Member"
                    break
        except Exception as _e:
            log.warning(f"dashboard ops overview role lookup failed user={user.get('id')} "
                        f"repo={owner}/{repo}: {type(_e).__name__}: {_e}")
            pass
        try:
            from src.kernel.domain_read import mgmt_lib
            _mg = mgmt_lib()
            _hit = _mg.find_repo_key_in(list(_repo_keys)) if _mg is not None else None
            if _hit is not None:
                _actual_repo_key = _hit
            else:
                _hit_key = _mgmt_dash.repo_key_in_candidates(_repo_keys)
                if _hit_key:
                    _actual_repo_key = _hit_key
        except Exception as _e:
            log.warning(f"dashboard ops overview repo key resolve failed user={user.get('id')} "
                        f"repo={owner}/{repo}: {type(_e).__name__}: {_e}")
            pass

    event_counts = {"pending": 0, "running": 0, "completed": 0, "failed": 0}
    for ev in recent_events:
        s = ev["status"]
        if s in event_counts:
            event_counts[s] += 1

    dev_scene = ""

    scenes = []
    scene_nodes = []
    _actual_repo_key = repo_key
    try:
        from src.kernel.domain_read import mgmt_lib
        _mg = mgmt_lib()
        _hit = _mg.find_repo_key_in(list(_repo_keys)) if _mg is not None else None
        if _hit is not None:
            _actual_repo_key = _hit
        else:
            _hit_key = _mgmt_dash.repo_key_in_candidates(_repo_keys)
            if _hit_key:
                _actual_repo_key = _hit_key
    except Exception:
        pass
    dev_scene_source = "none"
    try:
        from src.domains.mgmt.pipeline_config import get_scenes, get_pipeline_config
        scenes = get_scenes(repo_key=_actual_repo_key)
        scene_ids = {s["id"] for s in scenes}
        # Read the repo's configured default scene (raw, validate against scene_ids below).
        try:
            from src.domains.mgmt.public import resolve_repo_default_scene
            _repo_default_scene = str(
                resolve_repo_default_scene(_actual_repo_key).get("configured") or "").strip()
        except Exception as e:
            log.warning(f"Dashboard: repo default scene read failed ({_actual_repo_key}): {e}")
            _repo_default_scene = ""
        if _repo_default_scene and _repo_default_scene in scene_ids:
            dev_scene = _repo_default_scene
            dev_scene_source = "repo_default"
        else:
            dev_scene = ""
        # Recommend fallback when no valid repo default.
        if not dev_scene:
            try:
                _recommend_fallback = str(
                    (_mgmt_dash.scene_recommend_config(_actual_repo_key) or {})
                    .get("fallback_scene") or "").strip()
            except Exception as e:
                log.warning(f"Dashboard: recommend fallback read failed "
                            f"({_actual_repo_key}): {e}")
                _recommend_fallback = ""
            if _recommend_fallback and _recommend_fallback in scene_ids:
                dev_scene = _recommend_fallback
                dev_scene_source = "recommend_fallback"
        if dev_scene:
            cfg = get_pipeline_config(dev_scene, repo_key=_actual_repo_key)
            if cfg:
                scene_nodes = cfg.get("nodes", [])
    except Exception as e:
        log.warning(f"Dashboard: scene load failed: {e}")

    scene_by_agent = {n.get("tag") or n.get("id", ""): n for n in scene_nodes}
    from src.api.skill_display import build_skill_display_map, resolve_node_skill_display
    _uid_ctx = user.get("id", "")
    skill_display_map = build_skill_display_map(repo_key=repo_key, user_id=_uid_ctx,
                                                allow_user=False)
    for ag in agent_sessions:
        at = ag.get("agent_type", "")
        node = scene_by_agent.get(at)
        if node:
            _sk = node.get("skill", "")
            ag["skill"] = _sk
            if _sk:
                _sid = node.get("skill_id") or 0
                ag["skill_display_name"] = resolve_node_skill_display(
                    _sk, _sid, skill_display_map, repo_key=repo_key, user_id=_uid_ctx,
                    allow_user=False)
            else:
                ag["skill_display_name"] = ""
            ag["enabled_in_scene"] = node.get("enabled", True)
            ag["engine_runtime_ids"] = node.get("engine_runtime_ids", []) or []
        else:
            ag["skill"] = ""
            ag["skill_display_name"] = ""
            ag["enabled_in_scene"] = False
            ag["engine_runtime_ids"] = []

    from src.domains.mgmt.public import is_org_personal
    _org_id = user.get("org_id", 0)
    _is_personal_org = is_org_personal(_org_id) if _org_id else True
    _filter_org_id = 0 if _is_personal_org else _org_id
    agent_engines = {}
    try:
        from src.domains.runtime.public import instance_name, to_display
        from src.domains.runtime.engine.instances import page_type_of_instance
        _uname = user.get("username") or ""

        _cred_name_cache = {}

        def _cred_name(_cid):
            if not _cid:
                return ""
            if _cid in _cred_name_cache:
                return _cred_name_cache[_cid]
            _n = ""
            try:
                _cr = runtime_public.credential_brief(_cid)
                _n = (_cr[0] or "") if _cr else ""
            except Exception:
                _n = ""
            _cred_name_cache[_cid] = _n
            return _n
        _scope_labels = {"global": "全局", "user": "个人", "repo": "仓库", "local": "本机"}
        _eng_key = ("engines", repo_key, _uname, _filter_org_id)
        _eng_batch, _eng_hit = _meta_cache_get(_eng_key)
        if not _eng_hit:
            _eng_batch = runtime_public.query_engines_batch(repo_key, username=_uname)
            _meta_cache_put(_eng_key, _eng_batch)
        _all_engine_ids = sorted({
            int(e["runtime_id"])
            for _sc in ("global", "user", "repo", "local")
            for e in (_eng_batch.get(_sc) or [])
            if e.get("runtime_id")
        })
        _broadcast_disabled_map = {}
        if _all_engine_ids:
            from src.domains.runtime.public import runtime_broadcast_member_marks
            for _mark in runtime_broadcast_member_marks(_all_engine_ids):
                _broadcast_disabled_map[int(_mark["runtime_id"])] = _mark

        def _broadcast_info(_rid):
            _mark = _broadcast_disabled_map.get(int(_rid))
            if _mark:
                return {
                    "broadcast_enabled": False,
                    "broadcast_admissible": False,
                    "broadcast_disabled": True,
                    "broadcast_disabled_reason": (_mark.get("message")
                                                  or "broadcast_disabled"),
                }
            return {
                "broadcast_enabled": True,
                "broadcast_admissible": True,
                "broadcast_disabled": False,
                "broadcast_disabled_reason": "",
            }

        for atype in all_types:
            engines = []
            for _sc in ("global", "user", "repo", "local"):
                for _e in (_eng_batch.get(_sc) or []):
                    _tags = _e.get("tags") or []
                    if atype in _tags or "all" in _tags:
                        engines.append(_e)
            from src.domains.runtime.public import derive_runtime_health, derive_local_runtime_health
            import time as _time
            _now = _time.time()
            _seen_ids = set()
            _deduped = []
            for e in engines:
                _rid = e["runtime_id"]
                if _rid in _seen_ids:
                    continue
                _seen_ids.add(_rid)
                _deduped.append(e)
            from src.kernel.org_scope import filter_engines_by_org
            _deduped = filter_engines_by_org(_deduped, _filter_org_id, viewer=_uname)
            agent_engines[atype] = [{"id": e["runtime_id"],
                                     "name": instance_name(e["name"],
                                                          (e.get("device_name") or "")
                                                          or ((e.get("host_name") or _local_hostname()) if (e.get("credential_id") or 0) == 0 else ""),
                                                          e.get("credential_id", 0)),
                                     "name": instance_name(e["name"], e.get("device_name", ""), e.get("credential_id", 0)),
                                     "engine_name": to_display(e.get("name", "")),
                                     "worker_name": ((e.get("host_name") or "") if (e.get("credential_id") or 0) == 0
                                                     else _cred_name(e.get("credential_id") or 0)),
                                     "engine_uid": e.get("engine_uid") or "",
                                     "engine_type": e.get("name") or "",
                                     "page_type": page_type_of_instance(e.get("name") or ""),
                                     "role_tags": _parse_role_tags(e.get("role_tags_raw") or ""),
                                     "device": e.get("device_name", ""), "cred_name": e.get("owner_name", ""),
                                     "status": (derive_local_runtime_health(bool(e.get("installed")), bool(e.get("healthy")))
                                                if (e.get("credential_id") or 0) == 0
                                                else derive_runtime_health(e["status"], e.get("last_seen_at"), _now)),
                                     "tags": e.get("tags", []),
                                     "scene_tags": e.get("scene_tags", ["default"]),
                                     "scope": e.get("scope", "global"),
                                     "scope_label": _scope_labels.get(e.get("scope", "global"), ""),
                                     "alias": e.get("alias", ""),
                                     "sandbox_provider": ((e.get("name") or "").split(":")[2]
                                                          if (e.get("name") or "").count(":") >= 3 else ""),
                                     **_broadcast_info(e["runtime_id"])}
                                    for e in _deduped]
    except Exception as e:
        log.warning(f"dashboard agent_engines failed: {e}")

    metrics = {"total_events": len(recent_events), "active_agents": 0,
               "pending_events": event_counts["pending"], "failed_events": event_counts["failed"],
               "auto_resolution": 0.0, "events_week": 0, "avg_response": 0}
    try:
        import time as _time
        _week_cutoff = _time.strftime("%Y-%m-%d %H:%M:%S", _time.gmtime(_time.time() - 7 * 86400))
        _ev_key = ("dashboard_metrics", tuple(sorted(_repo_keys)))
        _ev, _ev_hit = _meta_cache_get(_ev_key, ttl=_DASHBOARD_METRICS_CACHE_TTL)
        if not _ev_hit:
            _ev = runtime_public.event_dashboard_metrics(_repo_keys, _week_cutoff)
            if _ev:
                _meta_cache_put(_ev_key, _ev)
        _ev = _ev or {}
        metrics["total_issues"] = _ev.get("total_issues", 0)
        completed = _ev.get("completed", 0)
        failed = _ev.get("failed", 0)
        total_done = completed + failed
        metrics["auto_resolution"] = round(completed / total_done * 100, 1) if total_done > 0 else 0.0
        metrics["events_week"] = _ev.get("events_week", 0)
        avg_dur = _ev.get("avg_duration")
        metrics["avg_response"] = round(avg_dur, 1) if avg_dur else 0
    except Exception:
        pass

    metrics["active_agents"] = sum(1 for a in agent_sessions if a["status"] == "running")

    _hh_key = ("host_health", _actual_repo_key)
    _hh, _hh_hit = _meta_cache_get(_hh_key)
    if not _hh_hit:
        _hh = _mgmt_dash.dashboard_host_health_any(_actual_repo_key)
        if any(_hh.get(k) is not None for k in ("webhook_state", "host_detail", "push_health")):
            _meta_cache_put(_hh_key, _hh)
    _hh = _hh or {}
    _webhook_state_value = _hh.get("webhook_state")
    _host_detail = _hh.get("host_detail")
    _push_health = _hh.get("push_health") or {}
    host_status = _check_host_status(owner, repo, _actual_repo_key,
                                     webhook_state=_webhook_state_value,
                                     detail=_host_detail)
    if _webhook_state_value is None:
        _webhook_state_value = ""
    _host_detail = _host_detail or {"step": "", "error": "", "updated_at": ""}
    _host_missing = _host_missing_items(host_status, _host_detail.get("step", "") if _host_detail else "")

    advanced_options = {}
    try:
        if dev_scene:
            _adv_raw = _mgmt_dash.pipeline_scene_advanced_options(dev_scene, _repo_keys)
            if _adv_raw:
                import json as _json
                advanced_options = _json.loads(_adv_raw)
    except Exception:
        pass

    from src.domains.mgmt.repo_web_urls import (
        issue_path_segment as _issue_path_segment,
        repo_url as _repo_page_url,
    )

    return {
        "repo": _actual_repo_key,
        "web_url": _repo_page_url(_actual_repo_key),
        "web_issue_segment": _issue_path_segment(_actual_repo_key),
        "role": role,
        "dev_scene": dev_scene,
        "dev_scene_source": dev_scene_source,
        "advanced_options": advanced_options,
        "_scenes": scenes,
        "metrics": metrics,
        "agents": agent_sessions,
        "agent_engines": agent_engines,
        "scene_nodes": scene_nodes,
        "host_status": host_status,
        "push_credential_health": _push_health.get("push_credential_health") or "",
        "expires_at": _push_health.get("expires_at") or "",
        "checked_at": _push_health.get("checked_at") or "",
        "webhook_state": _webhook_state_value,
        "host_step": _host_detail.get("step", ""),
        "host_error": _host_detail.get("error", ""),
    }

import re

from src.kernel.repo_key import repo_key_candidates


_HOST_PARTIAL_TIMEOUT_SECONDS = 1800
_HOST_PARTIAL_WEBHOOK_STEPS = {"create_webhook", "configure_webhook_url"}
_HOST_PARTIAL_TOKEN_STEPS = {"user_token"}



def _host_partial_stale(updated_at: str, timeout: int = _HOST_PARTIAL_TIMEOUT_SECONDS) -> bool:
    if not updated_at:
        return False
    try:
        from src.kernel.time_utils import db_now_str
        return str(updated_at) <= db_now_str(-timeout)
    except Exception:
        return False


def _host_partial_step_kind(step: str) -> str:
    if step in _HOST_PARTIAL_WEBHOOK_STEPS:
        return "webhook"
    if step in _HOST_PARTIAL_TOKEN_STEPS:
        return "token"
    return "bot"


def _host_missing_items(status: str, step: str = "") -> list[str]:
    if status == "bot_missing":
        return ["bot"]
    if status == "webhook_missing":
        return ["webhook"]
    if status == "partial":
        kind = _host_partial_step_kind(step)
        if kind == "webhook":
            return ["webhook"]
        if kind == "token":
            return ["token"]
        return ["bot"]
    return []



_META_CACHE_LOCK = threading.RLock()
_META_CACHE_TTL = 45.0
_DASHBOARD_METRICS_CACHE_TTL = 90.0
_META_CACHE_MAX = 512
_META_CACHE: OrderedDict = OrderedDict()


def _meta_cache_get(key, ttl: float = None):
    import time as _t
    _ttl = _META_CACHE_TTL if ttl is None else ttl
    with _META_CACHE_LOCK:
        hit = _META_CACHE.get(key)
        if hit is None:
            return None, False
        ts, val = hit
        if (_t.monotonic() - ts) > _ttl:
            _META_CACHE.pop(key, None)
            return None, False
        _META_CACHE.move_to_end(key)
        return val, True


def _meta_cache_put(key, val):
    import time as _t
    now = _t.monotonic()
    with _META_CACHE_LOCK:
        _META_CACHE[key] = (now, val)
        _META_CACHE.move_to_end(key)
        while len(_META_CACHE) > _META_CACHE_MAX:
            _META_CACHE.popitem(last=False)
    return val


add_subgroup_routes(router)
