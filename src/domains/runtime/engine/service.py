from src.kernel.user_ids import has_user_id, norm_uid
from src.kernel.db_errors import DB_ERRORS
import contextlib, hashlib, json, os, re, threading, time, uuid
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from src.kernel.session_manager import db, db_lock
from src.kernel.config import log, env_int as _env_int
from src.kernel.runtime_swallow_metrics import record_swallowed as _record_swallowed
from src.kernel.log_dedupe import alert_once, alert_state
from src.kernel.lock import (
    acquire_lock_with_retry,
    release_lock,
    repo_dispatch_lease_key,
)
from src.kernel.time_utils import normalize_event_time
from src.kernel.token_service import is_auth_401_error
from src.kernel.opt_truncate import opt_truncate
from src.kernel.issue_ident import native_issue_number, is_native_issue_ident
from src.domains.runtime.event_store import bounded_lock_wait
from src.domains.runtime.slotted_state import build_annotations, init_slotted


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
_DEFAULT_RT_DB = _rt_db


@contextlib.contextmanager
def _stale_read_cursor():
    from src.kernel import session_manager as _sm
    from src.kernel.bulk_read import reader as _reader
    if _sm._is_mysql_backend():
        with _reader("runtime") as c:
            yield c
        return
    _probe = None
    _in_memory = False
    try:
        _probe = db.cursor()
        _probe.execute("PRAGMA database_list")
        _rows = _probe.fetchall()
        _in_memory = any(_r[1] == "main" and not (_r[2] or "") for _r in (_rows or []))
    except Exception:
        _in_memory = True
    finally:
        if _probe is not None:
            try:
                _probe.close()
            except Exception:
                pass
    if _in_memory:
        _c = db.cursor()
        try:
            yield _c
        finally:
            try:
                _c.close()
            except Exception:
                pass
        return
    with _reader("runtime") as c:
        yield c


@contextlib.contextmanager
def _messages_write_db():
    if _rt_db is not _DEFAULT_RT_DB:
        yield _rt_db
        return
    conn = None
    try:
        from src.kernel import db_registry
        if not db_registry.uses_own_dsn("runtime"):
            from src.kernel import session_manager
            conn = session_manager.new_sqlite_connection()
    except Exception as _e:
        log.debug(f"messages write conn probe failed: {_e}")
        conn = None
    if conn is None:
        yield _rt_db
        return
    try:
        yield conn
    finally:
        try:
            conn.close()
        except Exception as _e:
            log.debug(f"messages write conn close failed: {_e}")


def _cursor_for(domain: str, write: bool = False):
    from src.kernel import db_registry as _dbreg

    return _dbreg.cursor_for(domain, write=write)


def _domain_route_label(domain: str) -> str:
    from src.kernel import db_registry as _dbreg

    try:
        return _dbreg.route_of(domain)
    except Exception as _e:
        return f"unavailable:{type(_e).__name__}"


from src.kernel.db_registry import host_label as _host_label


from src.domains.mgmt import public as _mgmt_token


def _get_task_token(task: dict) -> str:
    return _mgmt_token.task_token(task)

from src.domains.runtime.engine import cascade as _cascade
from src.kernel import cascade_converge_metrics as _cascade_metrics

try:
    from src.domains.mgmt.pipeline_config import ENGINE_PRIORITY_DEFAULT
except Exception as _prio_const_err:
    log.warning(f"engine service: import ENGINE_PRIORITY_DEFAULT failed: {_prio_const_err}, "
                f"fallback to literal 9")
    ENGINE_PRIORITY_DEFAULT = 9

_R16_ERROR_MESSAGES = {
    "TOKEN_EXPIRED": "user token expired or revoked",
    "GLOBAL_TOKEN_EXPIRED": "global bot token expired or revoked",
    "REPO_TOKEN_EXPIRED": "repo bot token expired or revoked",
    "SESSION_TOKEN_EXPIRED": "devops agent session token expired or revoked",
    "NO_TOKEN_AVAILABLE": "no token available for this repo",
}

SESSION_TOKEN_ISSUE_FAILED = "SESSION_TOKEN_ISSUE_FAILED"
SESSION_TOKEN_CONTEXT_MISSING = "SESSION_TOKEN_CONTEXT_MISSING"
SESSION_TOKEN_REISSUE_FAILED = "SESSION_TOKEN_REISSUE_FAILED"
SESSION_TOKEN_PREFLIGHT_FAILED = "SESSION_TOKEN_PREFLIGHT_FAILED"
_TOKEN_DIAG_MESSAGES = {
    SESSION_TOKEN_PREFLIGHT_FAILED: (
        "session token preflight failed before task env dispatch; empty token is not "
        "injected and session start is blocked"),
    SESSION_TOKEN_REISSUE_FAILED: (
        "session token reissue failed after requeue; a revoked snapshot token is "
        "removed when possible and the next execution reissues one via sync or runs "
        "without GRAPE_SESSION_TOKEN"),
    SESSION_TOKEN_ISSUE_FAILED: (
        "session token issue failed; task continues without GRAPE_SESSION_TOKEN "
        "(CLI falls back to GRAPE_AUTH_FILE/config)"),
    SESSION_TOKEN_CONTEXT_MISSING: (
        "session token not issued: missing dispatch context; task continues without "
        "GRAPE_SESSION_TOKEN (CLI falls back to GRAPE_AUTH_FILE/config)"),
}


def _token_diag_entry(error_code, reason):
    _reason = str(reason)[:500]
    return {
        "error_code": error_code,
        "reason": _reason,
        "message": _TOKEN_DIAG_MESSAGES.get(error_code, _reason),
        "diagnostic": True,
        "ts": datetime.now(timezone.utc).isoformat(),
    }


def _persist_task_diagnostic(task_id, entry):
    if not task_id:
        return
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
            row = c.fetchone()
            if not row:
                return
            _existing = []
            if row[0]:
                try:
                    _parsed = json.loads(row[0])
                    _existing = _parsed if isinstance(_parsed, list) else [row[0]]
                except Exception:
                    _existing = [row[0]]
            _existing = [e for e in _existing
                         if not (isinstance(e, dict)
                                 and e.get("error_code") == entry["error_code"])]
            _existing = (_existing + [entry])[-5:]
            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                      (json.dumps(_existing, ensure_ascii=False), task_id))
            _rt_db.commit()
    except Exception as e:
        log.warning(f"record session token diagnostic failed for {task_id}: {e}")


def issue_and_inject_session_token(env, *, session_key, repo_key, agent_type,
                                   user_id=0, task_id="", scope="dispatch",
                                   context_log_level="warning"):
    if not (repo_key and agent_type):
        _reason = (f"session token not issued: missing dispatch context "
                   f"(repo_key={'set' if repo_key else 'empty'}, "
                   f"agent_type={'set' if agent_type else 'empty'})")
        _entry = _token_diag_entry(SESSION_TOKEN_CONTEXT_MISSING, _reason)
        _persist_task_diagnostic(task_id, _entry)
        _log = log.error if context_log_level == "error" else log.warning
        _log(f"{scope}: {_reason} (task={task_id or '-'}); "
             "continuing without GRAPE_SESSION_TOKEN, CLI falls back to GRAPE_AUTH_FILE/config")
        return _entry
    try:
        from src.kernel.auth_sdk.auth_token import issue_session_token
        env["GRAPE_SESSION_TOKEN"] = issue_session_token(
            session_key=session_key, repo_key=repo_key,
            agent_type=agent_type, user_id=user_id or 0)
        env["GRAPE_CLI_MODE"] = "WORKER"
        return None
    except Exception as e:
        _reason = f"session token issue failed: {type(e).__name__}: {e}"
        _entry = _token_diag_entry(SESSION_TOKEN_ISSUE_FAILED, _reason)
        _persist_task_diagnostic(task_id, _entry)
        log.error(f"{scope}: {_reason} (task={task_id or '-'} repo={repo_key} agent={agent_type}); "
                  "continuing without GRAPE_SESSION_TOKEN, CLI falls back to GRAPE_AUTH_FILE/config")
        return _entry


def issue_and_inject_session_token_safe(env, *, log_scope, **kwargs):
    try:
        return issue_and_inject_session_token(env, **kwargs)
    except Exception as e:
        log.error(f"{log_scope}: session token diagnostic hook failed: {e}")
        return None

EXEC_MODE_AUTO = "auto"
EXEC_MODE_DIRECT = "direct"
EXEC_MODE_REMOTE = "queue_remote"

_DEFAULT_MODE = EXEC_MODE_AUTO


def _session_serial_conds_split(task_alias: str, holder_alias: str) -> tuple:
    return (
        f"({task_alias}.issue_session_id != '' AND {holder_alias}.issue_session_id = {task_alias}.issue_session_id)",
        f"({task_alias}.issue_session_id = '' AND {holder_alias}.agent_session_id = {task_alias}.agent_session_id)",
    )


def _session_serial_conds(task_alias: str, holder_alias: str) -> str:
    _by_issue, _by_agent = _session_serial_conds_split(task_alias, holder_alias)
    return f"{_by_issue} OR {_by_agent}"


def _session_serial_guard_sql(task_alias: str = "agent_tasks", holder_alias: str = "a2") -> str:
    _by_issue, _by_agent = _session_serial_conds_split(task_alias, holder_alias)
    return (
        f"NOT EXISTS (SELECT 1 FROM agent_tasks {holder_alias} "
        f"WHERE {holder_alias}.status IN ('dispatched','running') AND {_by_issue}) "
        f"AND NOT EXISTS (SELECT 1 FROM agent_tasks {holder_alias} "
        f"WHERE {holder_alias}.status IN ('dispatched','running') AND {_by_agent})"
    )


def _session_serial_holder(c, task_id: str) -> str:
    try:
        row = c.execute(
            "SELECT issue_session_id, agent_session_id FROM agent_tasks WHERE id=?",
            (task_id,)).fetchone()
        if not row:
            return ""
        _isid, _asid = row[0] or "", row[1] or ""
        if not _isid and not _asid:
            return ""
        c.execute(
            f"SELECT h.id FROM agent_tasks h "
            f"WHERE h.status IN ('dispatched','running') AND h.id<>? "
            f"AND EXISTS (SELECT 1 FROM agent_tasks t WHERE t.id=? AND ("
            f"{_session_serial_conds('t', 'h')})) "
            f"ORDER BY h.created_at ASC LIMIT 1",
            (task_id, task_id))
        _r = c.fetchone()
        return (_r[0] or "") if _r else ""
    except Exception as _e:
        log.warning(f"_session_serial_holder failed for task {task_id}: {_e}")
        return None
def _credential_repo_keys_locked(c, credential_id: int) -> list:
    cid = int(credential_id or 0)
    if cid <= 0:
        return []
    try:
        c.execute(
            "SELECT repo_key FROM grape_t_runtime_credential_repos "
            "WHERE credential_id=? ORDER BY seq, id", (cid,))
        return [str(r[0] or "") for r in (c.fetchall() or [])]
    except DB_ERRORS as _e:
        log.warning(f"credential repo list failed cid={cid}: {_e}")
        return []


_ENGINE_SCOPE_MISMATCH_ALERTED: dict[str, float] = alert_state("engine_scope_mismatch")
_ENGINE_SCOPE_MISMATCH_ALERT_TTL = _env_int(
    "GRAPE_ENGINE_SCOPE_MISMATCH_ALERT_TTL", 0, minimum=0,
    why="engine scope 不匹配告警去重窗口")
_ENGINE_SCOPE_MISMATCH_ALERT_MAX_KEYS = _env_int(
    "GRAPE_ENGINE_SCOPE_MISMATCH_ALERT_MAX_KEYS", 512, minimum=1,
    why="engine scope 不匹配告警去重表容量上限")


def _alert_engine_scope_mismatch_once(eid, owner_name, engine_uid,
                                      task_user_id, repo_key: str = "") -> bool:
    key = "|".join((str(eid or ""), str(engine_uid or ""),
                    str(norm_uid(task_user_id) or ""), repo_key or ""))
    if not alert_once("engine_scope_mismatch", key,
                      _ENGINE_SCOPE_MISMATCH_ALERT_TTL,
                      _ENGINE_SCOPE_MISMATCH_ALERT_MAX_KEYS):
        return False
    log.warning(
        "engine_scope_mismatch eid=%s owner_name=%r engine_uid=%r task_user_id=%r(%s) "
        "repo=%s", eid, owner_name, engine_uid, task_user_id,
        type(task_user_id).__name__, repo_key)
    return True


def _engine_scope_ok(c, eid, repo_key: str = "", task_user_id=0,
                     broadcast: bool = False,
                     repo_set_cache: dict | None = None) -> bool:
    try:
        from src.kernel.repo_key import from_repo_key as _frk
        c.execute(
            "SELECT rc.scope, rc.owner_id, rc.owner_name, COALESCE(rc.repo_key,''), "
            "COALESCE(rc.id,0) FROM agent_runtimes r "
            "LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id WHERE r.id=?",
            (int(eid),))
        sr = c.fetchone()
        if not sr:
            return True
        _scope = sr[0] or "global"
        _owner = sr[1] or ""
        _owner_name = sr[2] or ""
        _cred_repo_key = sr[3] or ""
        _cred_id = int(sr[4] or 0)
        if _scope == "repo":
            from src.kernel.repo_key import repo_key_claim_fold as _fold
            _repo_norm = _fold(_frk(repo_key) or repo_key or "")
            if not _repo_norm:
                return False
            _cached = (repo_set_cache.get(_cred_id)
                       if repo_set_cache is not None else None)
            if _cached is not None:
                _cands = set(_cached)
            else:
                _cands = _claim_repo_set(
                    _owner, tuple([_cred_repo_key]
                                  + _credential_repo_keys_locked(c, _cred_id)))
                if repo_set_cache is not None:
                    repo_set_cache[_cred_id] = {_fold(_frk(_x) or _x or "")
                                                for _x in _cands}
            _cand_norms = {_fold(_frk(_x) or _x or "") for _x in _cands}
            _cand_norms.discard("")
            if _repo_norm not in _cand_norms:
                return False
        elif _scope == "user" and has_user_id(task_user_id) and _owner_name:
            if broadcast:
                return False
            from src.domains.mgmt import public as _mgmt_public_acc
            _engine_uid = norm_uid(_mgmt_public_acc.account_id_by_username_valid_any(
                _owner_name, cursor=c) or 0)
            _deny = _engine_uid != norm_uid(task_user_id)
            if _deny:
                try:
                    _alert_engine_scope_mismatch_once(
                        eid, _owner_name, _engine_uid, task_user_id, repo_key)
                except Exception as _e:
                    log.debug(f"engine_scope_mismatch alert failed: {_e}")
                return False
    except Exception:
        return True
    return True


def _broadcast_enabled_value(raw) -> bool:
    from src.domains.runtime.engine.broadcast_policy import broadcast_enabled_value
    return broadcast_enabled_value(raw)


_engine_facts_cache = threading.local()


@contextlib.contextmanager
def _stale_sweep_facts_cache():
    _prev = getattr(_engine_facts_cache, "store", None)
    _engine_facts_cache.store = {}
    try:
        yield
    finally:
        _engine_facts_cache.store = _prev


def _engine_facts(c, eid, pool_tag: str = "", repo_key: str = "", task_user_id=0,
                  *, require_broadcast: bool = True):
    _cache = getattr(_engine_facts_cache, "store", None)
    if _cache is None:
        return _engine_facts_uncached(c, eid, pool_tag, repo_key, task_user_id,
                                      require_broadcast=require_broadcast)
    try:
        _key = (int(eid), pool_tag or "", repo_key or "", int(task_user_id or 0),
                bool(require_broadcast))
    except (TypeError, ValueError):
        return _engine_facts_uncached(c, eid, pool_tag, repo_key, task_user_id,
                                      require_broadcast=require_broadcast)
    if _key in _cache:
        _hit = _cache[_key]
        return dict(_hit) if _hit is not None else None
    _facts = _engine_facts_uncached(c, eid, pool_tag, repo_key, task_user_id,
                                    require_broadcast=require_broadcast)
    _cache[_key] = dict(_facts) if _facts is not None else None
    return _facts


def _engine_facts_uncached(c, eid, pool_tag: str = "", repo_key: str = "", task_user_id=0,
                           *, require_broadcast: bool = True):
    from src.domains.runtime.engine.health import engine_claimable_ok as _health_ok_fn
    _has_broadcast_col = True
    try:
        c.execute(
            "SELECT name, status, healthy, probe_status, last_seen_at, credential_id, installed, "
            "broadcast_enabled FROM agent_runtimes WHERE id=?", (int(eid),))
        r = c.fetchone()
    except Exception:
        _has_broadcast_col = False
        try:
            c.execute(
                "SELECT name, status, healthy, probe_status, last_seen_at, credential_id, installed "
                "FROM agent_runtimes WHERE id=?", (int(eid),))
            r = c.fetchone()
        except Exception:
            return None
    if not r:
        return None
    _facts = {
        "id": int(eid), "name": r[0] or str(eid), "status": r[1] or "",
        "healthy": r[2], "probe": r[3] or "", "last_seen_at": r[4],
        "cred": r[5] or 0, "installed": r[6],
    }
    _broadcast_ok = True
    if _has_broadcast_col:
        _broadcast_ok = _broadcast_enabled_value(r[7])
    _facts["broadcast_ok"] = _broadcast_ok
    _facts["require_broadcast"] = bool(require_broadcast)
    _facts["health_ok"] = bool(_health_ok_fn(
        _facts["cred"], _facts["status"], _facts["healthy"], _facts["installed"],
        _facts["last_seen_at"], stale_seconds=_RUNTIME_STALE_SECONDS))
    from src.domains.runtime.engine.health import probe_status_allows_claim as _allows_claim
    _facts["probe_ok"] = not (
        _facts["cred"] and not _allows_claim(_facts["probe"]))
    _facts["physical"] = _facts["health_ok"] and _facts["probe_ok"]
    if _facts["physical"]:
        try:
            c.execute(
                "SELECT 1 FROM engine_capabilities WHERE runtime_id=? AND enabled=1 "
                "AND (tag=? OR tag='all') LIMIT 1", (_facts["id"], pool_tag))
            _facts["tag_ok"] = bool(c.fetchone())
        except Exception:
            return None
        _facts["scope_ok"] = _engine_scope_ok(
            c, _facts["id"], repo_key=repo_key, task_user_id=task_user_id,
            broadcast=require_broadcast)
    else:
        _facts["tag_ok"] = False
        _facts["scope_ok"] = False
    try:
        from src.domains.runtime.engine import backend_health as _bh_reach
        _facts["backend_ok"] = bool(_bh_reach.claim_allowed(_facts["id"], cursor=c))
    except Exception:
        _facts["backend_ok"] = True
    _facts["usable"] = (_facts["physical"] and _facts["backend_ok"]
                        and _facts["tag_ok"] and _facts["scope_ok"]
                        and (_facts["broadcast_ok"] if require_broadcast else True))
    return _facts


def _check_pool_engines_reachable(engine_ids: list, tag: str, repo_key: str = "", task_user_id=0,
                                  *, require_broadcast: bool = True,
                                  probe_errors: list | None = None) -> bool:
    with _stale_read_cursor() as c:
        for eid in engine_ids:
            try:
                _facts = _engine_facts(c, eid, tag, repo_key, task_user_id,
                                       require_broadcast=require_broadcast)
            except Exception as e:
                log.debug(f"service: engine facts probe failed engine={eid} tag={tag}: {e}")
                if probe_errors is not None:
                    probe_errors.append(eid)
                continue
            if _facts is None:
                _row_exists = True
                try:
                    c.execute("SELECT 1 FROM agent_runtimes WHERE id=?", (int(eid),))
                    _row_exists = bool(c.fetchone())
                except Exception:
                    _row_exists = True
                if _row_exists:
                    log.debug(f"service: engine facts unreadable engine={eid} tag={tag}")
                    if probe_errors is not None:
                        probe_errors.append(eid)
                continue
            if _facts["usable"]:
                return True
    return False


def _sync_event_failed(seq, reason: str, exit_code: int = 1, completed_at: str = "",
                       failure_info: dict | None = None):
    if not seq:
        return
    try:
        from src.domains.runtime.event_store import update_event_complete
        update_event_complete(
            seq, "failed", exit_code=exit_code,
            completed_at=completed_at or datetime.now(timezone.utc).isoformat(),
            result=(reason or "")[:200], failure_info=failure_info)
    except Exception as _e:
        log.warning(f"_sync_event_failed failed for seq={seq}: {_e}")


def _engine_failure_detail(c, eid, name: str, bucket: str, facts: dict | None) -> dict:
    _device = ""
    _cid = int((facts or {}).get("cred") or 0)
    if _cid:
        try:
            c.execute("SELECT COALESCE(device_name,'') FROM runtime_credentials WHERE id=?",
                      (_cid,))
            _row = c.fetchone()
            if _row:
                _device = _row[0] or ""
        except Exception:
            _device = ""
    _instance = ""
    try:
        from src.domains.runtime.engine.instances import instance_name
        _instance = instance_name(name or "engine", _device, _cid)
    except Exception:
        _instance = ""
    return {"engine_id": int(eid), "engine_name": name, "bucket": bucket,
            "engine_device": _device, "engine_instance": _instance}


def _classify_pool_unreachable_reasons(c, engine_ids: list, pool_tag: str = "",
                                       repo_key: str = "", task_user_id=0,
                                       *, collect: list | None = None) -> dict:
    _buckets = {"offline": [], "stale_heartbeat": [], "backend_degraded": [],
                "no_tag": [], "scope_mismatch": [], "engine_missing": [],
                "unclassified": []}

    def _place(bucket: str, name: str, eid, facts: dict | None):
        _buckets[bucket].append(name)
        if collect is not None:
            collect.append(_engine_failure_detail(c, eid, name, bucket, facts))

    for _eid in engine_ids:
        try:
            _f = _engine_facts(c, _eid, pool_tag, repo_key, task_user_id)
        except Exception:
            _f = None
        if not _f:
            _row_exists = True
            try:
                c.execute("SELECT 1 FROM agent_runtimes WHERE id=?", (int(_eid),))
                _row_exists = bool(c.fetchone())
            except Exception:
                _row_exists = True
            _place("engine_missing" if not _row_exists else "offline", str(_eid), _eid, None)
            continue
        from src.domains.runtime.engine.health import probe_status_allows_claim as _allows_claim
        _name = _f["name"]
        if not _f["physical"]:
            if not _f["health_ok"]:
                if _f["cred"] == 0 or _f["status"] not in ("online", "active"):
                    _place("offline", _name, _eid, _f)
                elif (_f["healthy"] if _f["healthy"] is not None else 0) != 1 \
                        or not _allows_claim(_f["probe"]):
                    _place("offline", _name, _eid, _f)
                else:
                    _place("stale_heartbeat", _name, _eid, _f)
            else:
                _place("offline", _name, _eid, _f)
            continue
        if not _f["backend_ok"]:
            _place("backend_degraded", _name, _eid, _f)
            continue
        if not _f["tag_ok"]:
            _place("no_tag", _name, _eid, _f)
            continue
        if not _f["scope_ok"]:
            _place("scope_mismatch", _name, _eid, _f)
            continue
        _place("unclassified", _name, _eid, _f)
    return _buckets


def _fail_task_with_reason(c, task_id: str, reason: str, now_iso: str = "", log_msg: str = "",
                           failure_info: dict | None = None, errors_value: str | None = None):
    from datetime import datetime, timezone
    _now = now_iso or datetime.now(timezone.utc).isoformat()
    try:
        c.execute(
            "UPDATE agent_tasks SET status='failed', result_text='', errors=?, "
            "completed_at=?, stream_ended=1, exit_code=COALESCE(exit_code, 1) "
            "WHERE id=? AND status='queued'",
            (errors_value if errors_value is not None else reason, _now, task_id))
        if c.rowcount:
            _rt_db.commit()
            log.warning(log_msg or f"task {task_id} failed: {reason[:120]}")
            c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
            _es = c.fetchone()
            if _es and _es[0]:
                _sync_event_failed(_es[0], reason, completed_at=_now,
                                   failure_info=failure_info)
    except Exception as _e:
        log.warning(f"_fail_task_with_reason failed for task {task_id}: {_e}")
        try:
            _rt_db.rollback()
        except Exception as _swallow_e:
            log.warning(f"_fail_task_with_reason: swallowed exception: {_swallow_e}")
            _record_swallowed("service._fail_task_with_reason")


def _fail_task_chat_unclaimed(c, task_id: str, runtime_id: int, reason: str,
                              waited_seconds: int):
    from datetime import datetime, timezone
    _now = datetime.now(timezone.utc).isoformat()
    _reason = (f"[chat_unclaimed] chat 任务排队超过 {waited_seconds}s 未被认领，"
               f"目标引擎（id={runtime_id}）当前不可认领（reason={reason}），"
               f"任务停止排队（Issue #4742）")
    try:
        c.execute(
            "UPDATE agent_tasks SET status='failed', result_text='', errors=?, "
            "completed_at=?, stream_ended=1, exit_code=COALESCE(exit_code, 1) "
            "WHERE id=? AND status='queued'",
            (_reason, _now, task_id))
        if c.rowcount:
            _rt_db.commit()
            log.warning(f"_check_stale_queued_tasks: chat task {task_id} unclaimed "
                        f"past {waited_seconds}s, engine {runtime_id} unclaimable "
                        f"(reason={reason}) -> failed (Issue #4742)")
            c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
            _es = c.fetchone()
            if _es and _es[0]:
                _sync_event_failed(_es[0], _reason, completed_at=_now)
    except Exception as _e:
        log.warning(f"_fail_task_chat_unclaimed failed for task {task_id}: {_e}")
        try:
            _rt_db.rollback()
        except Exception as _swallow_e:
            log.warning(f"_fail_task_chat_unclaimed: swallowed exception: {_swallow_e}")
            _record_swallowed("service._fail_task_chat_unclaimed")
_DISPATCH_TRANSIENT_BUCKETS = ("offline", "stale_heartbeat", "backend_degraded")
_DISPATCH_RETRY_CODE = "DISPATCH_TRANSIENT_RETRY"
_DISPATCH_RETRY_EXHAUSTED_CODE = "DISPATCH_TRANSIENT_RETRY_EXHAUSTED"
_DISPATCH_RETRY_LOG_TAG = "[DISPATCH_TRANSIENT_RETRY]"


def _dispatch_retry_state(c, task_id: str):
    try:
        _cols = _table_columns("agent_tasks") or set()
    except Exception:
        _cols = set()
    _has_park = "queue_parked_until" in _cols
    _sel = ("status, errors, event_seq, issue_id, agent_type"
            + (", queue_parked_until" if _has_park else ""))
    try:
        c.execute(f"SELECT {_sel} FROM agent_tasks WHERE id=?", (task_id,))
        _row = c.fetchone()
    except Exception:
        return None
    if not _row:
        return None
    return {
        "status": _row[0] or "",
        "errors_text": _row[1] or "",
        "event_seq": _row[2],
        "issue_id": _row[3] or "",
        "agent_type": _row[4] or "",
        "parked_until": ((_row[5] or "") if _has_park and len(_row) > 5 else ""),
        "has_park": _has_park,
    }


def _dispatch_retry_attempt(entries: list) -> int:
    _attempts = []
    for _e in (entries or []):
        if isinstance(_e, dict) and _e.get("error_code") == _DISPATCH_RETRY_CODE:
            try:
                _attempts.append(int(_e.get("attempt") or 0))
            except (TypeError, ValueError):
                log.debug("suppressed exception")
                continue
    return max(_attempts) if _attempts else 0


def _dispatch_park_seconds(attempt: int) -> tuple[str, int]:
    from src.domains.runtime.pipeline.dispatch_closure import (
        DEFAULT_RETRY_DELAYS, retry_delay_seconds)
    try:
        _secs = int(retry_delay_seconds(attempt, DEFAULT_RETRY_DELAYS))
    except Exception:
        _secs = DEFAULT_RETRY_DELAYS[0]
    _until = (datetime.now(timezone.utc) + timedelta(seconds=_secs)).isoformat()
    return _until, _secs


def _dispatch_record(code: str, attempt: int, max_retries: int,
                     reason_detail: str, parked_until: str = "",
                     park_secs: int = 0) -> dict:
    from src.domains.runtime.engine.transient_retry import (
        DISPATCH_UNREACHABLE, failure_hints)
    _rec = {
        "error_code": code,
        "error_class": DISPATCH_UNREACHABLE,
        "max": max_retries,
        "reason": reason_detail[:200],
        **failure_hints(DISPATCH_UNREACHABLE),
    }
    if code == _DISPATCH_RETRY_EXHAUSTED_CODE:
        _rec["attempts"] = attempt
    else:
        _rec.update({"attempt": attempt, "next_retry_at": parked_until,
                     "park_seconds": park_secs})
    return _rec


def _without_dispatch_retry(entries: list) -> list:
    return [e for e in entries
            if not (isinstance(e, dict)
                    and e.get("error_code") in (_DISPATCH_RETRY_CODE,
                                                _DISPATCH_RETRY_EXHAUSTED_CODE))]


def _write_dispatch_exhausted(c, task_id: str, reason: str, reason_detail: str,
                              entries: list, prior: int, max_retries: int,
                              engine_details: list | None = None) -> str:
    from src.domains.runtime.engine.transient_retry import DISPATCH_UNREACHABLE
    _exhausted = _dispatch_record(_DISPATCH_RETRY_EXHAUSTED_CODE, prior,
                                  max_retries, reason_detail)
    _records = _without_dispatch_retry(entries)
    _records.append(_exhausted)
    _attempts = int(_exhausted["attempts"] or 0)
    _final_reason = f"{reason}；自动重试 {_attempts}/{max_retries} 次耗尽"
    try:
        log.error(f"{_DISPATCH_RETRY_LOG_TAG} task {task_id} transient dispatch "
                  f"unreachable exhausted after {_attempts}/{max_retries} retries: "
                  f"{reason_detail[:200]}")
    except Exception as _swallow_e:
        log.warning(f"_write_dispatch_exhausted: swallowed exception: {_swallow_e}")
        _record_swallowed("service._write_dispatch_exhausted")
    _failure_info = {
        "error_type": "DispatchError", "phase": "dispatch",
        "message": _final_reason, "error_class": DISPATCH_UNREACHABLE,
        "retryable": True, "suggested_action": "redispatch",
        "attempts": _attempts, "max": max_retries,
    }
    if engine_details:
        _failure_info["engines"] = engine_details
    _fail_task_with_reason(
        c, task_id, _final_reason, datetime.now(timezone.utc).isoformat(),
        log_msg=f"task {task_id} failed: transient dispatch unreachable exhausted "
                f"({_attempts}/{max_retries}, Issue #5098)",
        failure_info=_failure_info,
        errors_value=json.dumps(_records, ensure_ascii=False))
    return "exhausted"


def _write_dispatch_park(c, task_id: str, state: dict, records: list, *,
                         attempt: int, max_retries: int, parked_until: str,
                         park_secs: int) -> str:
    try:
        from src.domains.runtime.engine.transient_retry import (
            TASK_ERROR_SLOTS as _slots, _prune_task_errors as _prune)
        records = _prune(records, _slots)
    except Exception:
        records = records[-5:]
    _sets = ["errors=?"]
    _params = [json.dumps(records, ensure_ascii=False)]
    if state["has_park"]:
        _sets.append("queue_parked_until=?")
        _params.append(parked_until)
    try:
        from src.domains.runtime.engine.queued_baseline import (
            queued_baseline_set_fragment as _qset)
        _qsql, _qparam = _qset()
    except Exception:
        _qsql, _qparam = "", ()
    _params.append(task_id)
    try:
        c.execute(
            f"UPDATE agent_tasks SET {', '.join(_sets)}{_qsql} "
            "WHERE id=? AND status='queued'",
            tuple(_params[:-1]) + tuple(_qparam) + (_params[-1],))
        if c.rowcount <= 0:
            return "skipped"
        _evt = state.get("event_seq")
        if _evt:
            try:
                c.execute(
                    "UPDATE events SET status='pending', result=? "
                    "WHERE seq=? AND status IN ('running','pending','dispatched','queued')",
                    (f"引擎瞬时不可达，已安排自动重试（{attempt}/{max_retries}，"
                     f"下次约 {park_secs}s 后，Issue #5098）", _evt))
            except Exception as _ee:
                log.warning(f"{_DISPATCH_RETRY_LOG_TAG} task {task_id} sync event pending "
                            f"failed: {_ee}")
        _rt_db.commit()
    except Exception as _we:
        log.warning(f"{_DISPATCH_RETRY_LOG_TAG} task {task_id} park write failed: {_we}")
        try:
            _rt_db.rollback()
        except Exception as _swallow_e:
            log.warning(f"_write_dispatch_park: swallowed exception: {_swallow_e}")
            _record_swallowed("service._write_dispatch_park")
        return "skipped"
    log.warning(f"{_DISPATCH_RETRY_LOG_TAG} task {task_id} transient dispatch unreachable "
                f"-> retry {attempt}/{max_retries} parked {park_secs}s until {parked_until}")
    return "parked"


def _has_active_target_event(c, issue_id, agent_type, exclude_seq) -> bool:
    if not issue_id or not agent_type:
        return False
    try:
        c.execute(
            "SELECT 1 FROM events WHERE issue_id=? AND agent_type=? "
            "AND event_type='a2a_event' AND status IN ('running','dispatched','queued') "
            "AND seq!=? LIMIT 1",
            (str(issue_id), str(agent_type), int(exclude_seq or 0)))
        return c.fetchone() is not None
    except Exception as _e:
        log.warning(f"dispatch retry: active event guard failed "
                    f"issue={issue_id} agent={agent_type}: {_e}")
        return False


def _handle_dispatch_transient_unreachable(c, task_id: str, reason: str,
                                           reason_detail: str,
                                           engine_details: list | None = None) -> str:
    from src.domains.runtime.engine.transient_retry import parse_task_errors
    try:
        from src.kernel.config import dispatch_transient_retry_max
        _max = int(dispatch_transient_retry_max())
    except Exception:
        _max = 2
    if _max <= 0:
        return "immediate"
    _state = _dispatch_retry_state(c, task_id)
    if not _state or _state["status"] != "queued":
        return "skipped"
    _parked = _state.get("parked_until") or ""
    if _parked:
        try:
            from src.domains.runtime.engine.health import parse_dt as _parse_dt
            _ts = _parse_dt(_parked)
            if _ts is not None and _ts > datetime.now(timezone.utc).timestamp():
                return "skipped"
        except Exception:
            log.debug("suppressed exception")
    _entries = parse_task_errors(_state["errors_text"])
    _prior = _dispatch_retry_attempt(_entries)
    from src.domains.runtime.pipeline.dispatch_closure import plan_dispatch_retry
    _plan = plan_dispatch_retry(
        _prior, has_active_event=_has_active_target_event(
            c, _state.get("issue_id"), _state.get("agent_type"),
            _state.get("event_seq")), max_retries=_max)
    if not _plan.get("retry"):
        if _plan.get("reason") == "target_active_event":
            log.warning(f"{_DISPATCH_RETRY_LOG_TAG} task {task_id} retry rejected: "
                        f"target has active event for "
                        f"{_state.get('issue_id')}/{_state.get('agent_type')}")
            return "skipped"
        return _write_dispatch_exhausted(c, task_id, reason, reason_detail,
                                         _entries, _prior, _max,
                                         engine_details=engine_details)
    _attempt = int(_plan.get("attempt") or (_prior + 1))
    _parked_until, _park_secs = _dispatch_park_seconds(_attempt)
    _records = _without_dispatch_retry(_entries)
    _records.append(_dispatch_record(_DISPATCH_RETRY_CODE, _attempt, _max,
                                     reason_detail, _parked_until, _park_secs))
    return _write_dispatch_park(c, task_id, _state, _records, attempt=_attempt,
                                max_retries=_max, parked_until=_parked_until,
                                park_secs=_park_secs)


def _fail_task_pool_unreachable(c, task_id: str, engine_ids: list, pool_tag: str = "",
                                repo_key: str = "", task_user_id: int = 0, note: str = "",
                                explicit: bool = False):
    from datetime import datetime, timezone
    _engine_details: list = []
    _buckets = _classify_pool_unreachable_reasons(
        c, engine_ids, pool_tag, repo_key, task_user_id, collect=_engine_details)
    _parts = []
    if _buckets["offline"]:
        _parts.append(f"离线（{', '.join(_buckets['offline'])}）")
    if _buckets["stale_heartbeat"]:
        _parts.append(f"心跳过期（{', '.join(_buckets['stale_heartbeat'])}）")
    if _buckets["no_tag"]:
        _parts.append(f"无对应标签能力（{', '.join(_buckets['no_tag'])}）")
    if _buckets["scope_mismatch"]:
        _parts.append(f"scope 不匹配（{', '.join(_buckets['scope_mismatch'])}）")
    if _buckets["backend_degraded"]:
        _parts.append(f"后端健康降级（{', '.join(_buckets['backend_degraded'])}）")
    if _buckets["engine_missing"]:
        _parts.append(f"引擎行缺失（{', '.join(_buckets['engine_missing'])}）")
    if _buckets["unclassified"]:
        _parts.append(f"未归类（{', '.join(_buckets['unclassified'])}）")
    try:
        _tag_bucket = _classify_unclaimed_reason(
            c, engine_ids, pool_tag, repo_key=repo_key, task_user_id=task_user_id)
    except Exception:
        _tag_bucket = ""
    if _tag_bucket == "tag_map_empty":
        _record_task_pool_tag_empty(pool_tag, repo_key, _tag_bucket)
        _parts.append("标签映射空集（tag_map_empty）")
    _reason_detail = '；'.join(_parts) or '未知原因'
    _now = datetime.now(timezone.utc).isoformat()
    _lead = (f"指定引擎集合（{len(engine_ids)} 台）全部不可用"
             if explicit else f"绑定的 {len(engine_ids)} 台引擎全部不可达")
    _reason = (f"{_lead}，任务停止派发"
               f"{'，标签=' + pool_tag if pool_tag else ''}：{_reason_detail}"
               f"（grape#253）")
    if note:
        _reason += f"；{note}"
    _transient = any(_buckets[_k] for _k in _DISPATCH_TRANSIENT_BUCKETS)
    if _transient:
        _outcome = _handle_dispatch_transient_unreachable(
            c, task_id, _reason, _reason_detail, engine_details=_engine_details)
        if _outcome in ("parked", "skipped", "exhausted"):
            return
    try:
        from src.domains.runtime.engine.transient_retry import (
            DISPATCH_PERMANENT, DISPATCH_UNREACHABLE, failure_hints)
        _error_class = DISPATCH_UNREACHABLE if _transient else DISPATCH_PERMANENT
        _hints = failure_hints(_error_class)
    except Exception:
        _error_class = "dispatch_unreachable_permanent"
        _hints = {"retryable": False, "suggested_action": "manual_intervention"}
    _failure_info = {
        "error_type": "DispatchError", "phase": "dispatch",
        "message": _reason, "error_class": _error_class,
        "retryable": bool(_hints.get("retryable")),
        "suggested_action": _hints.get("suggested_action", ""),
    }
    if _engine_details:
        _failure_info["engines"] = _engine_details
    if _hints.get("action_label"):
        _failure_info["action_label"] = _hints["action_label"]
    _fail_task_with_reason(
        c, task_id, _reason, _now,
        log_msg=f"task {task_id} failed: pool engines {engine_ids} all unreachable "
                f"({_error_class}, grape#253)",
        failure_info=_failure_info)


def _enqueue_explicit_pool_reachability_gate(c, *, task_id: str, engine_ids: list,
                                             pool_tag: str, repo_key: str = "",
                                             task_user_id: int = 0) -> str:
    if not task_id or not engine_ids:
        return "keep"
    _probe_errors: list = []
    try:
        _reachable = _check_pool_engines_reachable(
            engine_ids, pool_tag, repo_key=repo_key, task_user_id=task_user_id,
            require_broadcast=False, probe_errors=_probe_errors)
    except Exception as _probe_e:
        log.warning(f"enqueue: explicit pool reachability probe failed, keep queued "
                    f"task={task_id} engines={engine_ids} tag={pool_tag}: {_probe_e}")
        return "fail_open"
    if _reachable:
        return "keep"
    if _probe_errors:
        log.warning(f"enqueue: explicit pool reachability probe error(s), keep queued "
                    f"task={task_id} engines={engine_ids} errors={_probe_errors} "
                    f"tag={pool_tag}")
        return "fail_open"
    try:
        _fail_task_pool_unreachable(
            c, task_id, engine_ids, pool_tag, repo_key=repo_key,
            task_user_id=task_user_id, explicit=True)
        return "converged"
    except Exception as _fail_e:
        log.warning(f"enqueue: explicit pool unreachable convergence failed, keep queued "
                    f"task={task_id} engines={engine_ids}: {_fail_e}")
        return "fail_open"


def _engine_has_free_slot(c, eid, *, fail_open: bool = True) -> bool:
    """引擎是否仍可接取：引擎空槽 **且** 所属 worker（凭据）未饱和。

    引擎维度复用 ``_real_active_count``；worker 维度复用
    ``worker_capacity.worker_verdict``（与 claim_by_tag / 派发判定同尺子）——引擎
    仍有空槽但同凭据下合计已达上限时，该引擎实际接不了活，归因必须据此判满载，否则
    会把 worker 饱和误归 ``unclaimed``。

    ``fail_open`` 决定容量事实读取异常时的取向：归因侧默认 True（单次读失败不得把可
    认领引擎提前判满载）；优先级闸传 False（读不到容量不得据此压制低优引擎）。
    Lock contract：调用方已持有 db_lock。
    """
    try:
        c.execute("SELECT max_concurrent, credential_id FROM agent_runtimes WHERE id=?",
                  (int(eid),))
        _r = c.fetchone()
        if _r:
            _mc, _cid = _r[0], (_r[1] or 0)
            if _mc and _real_active_count(c, int(eid)) >= _mc:
                return False
            _w = _worker_verdict(c, int(_cid))
            if _w and _w.get("blocked"):
                return False
        return True
    except Exception as e:
        log.warning(f"engine_has_free_slot: capacity read failed eid={eid} "
                    f"fail_open={fail_open}: {e}")
        return fail_open


def _engines_free_slot_map(c, engine_ids) -> dict:
    """批量取一轮扫描所需的容量事实：``{eid: 是否可接取}``。

    与 ``_engine_has_free_slot`` 同一判定（引擎 ``max_concurrent`` vs
    ``_real_active_count``，且所属凭据 worker 未饱和），用聚合查询覆盖全部候选引擎，
    调用方按轮缓存结果，避免「任务数 × 引擎数」次 SQL 扇出。读失败返回 ``{}``，调用方
    按 fail-open 取向处理而不是断言满载。
    Lock contract：调用方已持有 db_lock。
    """
    ids: list[int] = []
    for eid in engine_ids or []:
        try:
            v = int(eid)
        except (TypeError, ValueError):
            log.debug("suppressed exception")
            continue
        if v > 0 and v not in ids:
            ids.append(v)
    if not ids:
        return {}
    from src.domains.runtime.engine.worker_capacity import worker_verdicts as _wvs
    ph = ",".join("?" for _ in ids)
    _slot_ph = ",".join("?" for _ in _SLOT_OCCUPYING_STATUSES)
    try:
        c.execute(
            f"SELECT id, max_concurrent, credential_id FROM agent_runtimes WHERE id IN ({ph})",
            tuple(ids))
        _cfg = {int(r[0]): (r[1], int(r[2] or 0)) for r in c.fetchall()}
        c.execute(
            "SELECT runtime_id, COUNT(*) FROM agent_tasks WHERE runtime_id IN ("
            f"{ph}) AND status IN ({_slot_ph}) "
            "GROUP BY runtime_id", tuple(ids) + _SLOT_OCCUPYING_STATUSES)
        _active = {int(r[0]): int(r[1] or 0) for r in c.fetchall()}
        _worker = _wvs(c, [cid for _mc, cid in _cfg.values()])
    except Exception as e:  # noqa: BLE001 - 读失败交调用方 fail-open
        log.warning(f"engines_free_slot_map: capacity batch read failed ids={ids}: {e}")
        return {}

    def _free(eid: int) -> bool:
        cfg = _cfg.get(eid)
        if not cfg:
            return True
        mc, cid = cfg
        if mc and _active.get(eid, 0) >= mc:
            return False
        w = _worker.get(cid)
        if w and w.get("blocked"):
            return False
        return True

    return {eid: _free(eid) for eid in ids}


def _classify_unclaimed_reason(c, engine_ids: list, pool_tag: str = "",
                               repo_key: str = "", task_user_id=0,
                               *, require_broadcast: bool = True,
                               facts_cache: dict | None = None) -> str:
    if not engine_ids:
        return "physically_unreachable"
    _physical = []
    _tag_capable = False
    _usable = []
    _broadcast_off = []
    _backend_blocked = False
    for _eid in engine_ids:
        if facts_cache is not None and int(_eid) in facts_cache:
            _f = facts_cache[int(_eid)]
        else:
            try:
                _f = _engine_facts(c, _eid, pool_tag, repo_key, task_user_id,
                                   require_broadcast=require_broadcast)
            except Exception:
                _f = None
        if not _f or not _f["physical"]:
            continue
        _physical.append(int(_eid))
        if _f["tag_ok"]:
            _tag_capable = True
        if not _f["backend_ok"]:
            _backend_blocked = True
            continue
        if not (_f["tag_ok"] and _f["scope_ok"]):
            continue
        if require_broadcast and not _f["broadcast_ok"]:
            _broadcast_off.append(int(_eid))
            continue
        _usable.append(int(_eid))
    if not _physical:
        return "physically_unreachable"
    if not _tag_capable:
        return "tag_map_empty"
    if not _usable:
        if _broadcast_off:
            if any(_engine_has_free_slot(c, _eid) for _eid in _broadcast_off):
                return "broadcast_disabled"
            return "all_busy"
        return "backend_degraded" if _backend_blocked else "capability_mismatch"
    for _eid in _usable:
        if _engine_has_free_slot(c, _eid):
            return "unclaimed"
    return "all_busy"
def _classify_unclaimed_engine_reason(c, eid, pool_tag: str = "", repo_key: str = "",
                                      task_user_id=0, *, require_broadcast: bool = True,
                                      facts: dict | None = None) -> str:
    if facts is not None:
        _f = facts
    else:
        try:
            _f = _engine_facts(c, eid, pool_tag, repo_key, task_user_id,
                               require_broadcast=require_broadcast)
        except Exception as _e:
            log.warning(f"engine facts collection failed eid={eid}: {_e}")
            return "facts_unavailable"
    if not _f or not _f["physical"]:
        return "physically_unreachable"
    if not _f["backend_ok"]:
        return "backend_degraded"
    if not _f["tag_ok"]:
        return "tag_map_empty"
    if not _f["scope_ok"]:
        return "capability_mismatch"
    if require_broadcast and not _f["broadcast_ok"]:
        return ("broadcast_disabled" if _engine_has_free_slot(c, int(eid))
                else "all_busy")
    return "unclaimed" if _engine_has_free_slot(c, int(eid)) else "all_busy"


def _record_task_pool_tag_empty(pool_tag: str, repo_key: str,
                                reason: str = "tag_map_empty") -> None:
    try:
        from src.domains.insight import observability as _obs
        _obs.record_task_pool_tag_empty(pool_tag, repo_key, reason)
    except Exception:
        return


_UNCLAIMED_REASON_TEXT = {
    "all_busy": "池内引擎全部满载（all_busy）",
    "backend_degraded": "池内引擎后端健康降级（backend_degraded）",
    "broadcast_disabled": "引擎已关闭广播、未作为广播候选被认领（broadcast_disabled）",
    "capability_mismatch": "池内引擎能力标签/scope 不匹配（capability_mismatch）",
    "tag_map_empty": "池内不存在任何绑定该标签的引擎（tag_map_empty）",
    "physically_unreachable": "池内引擎物理不可达（physically_unreachable）",
    "unclaimed": "池内引擎空闲但无 claimer 认领（unclaimed）",
}


def _fail_task_pool_unclaimed(c, task_id: str, engine_ids: list, pool_tag: str = "",
                              waited_seconds: int = 0, note: str = "",
                              repo_key: str = "", task_user_id: int = 0,
                              explicit: bool = False,
                              *, broadcast: bool = False, require_broadcast: bool = True):
    """Issue #1487/#3635：池内引擎可达但超过硬窗口仍无人认领 → 诚实失败。

    与 _fail_task_pool_unreachable 的区别：**引擎是好的**，只是没有引擎来领
    （引擎进程没跑、被更高优先级任务占满、或本机 claimer 未覆盖该 tag）。
    因此不能复用「全部不可达 + 四分类」文案——那会把可达引擎误报成离线。
    Issue #3635 把原因细分为 all_busy / capability_mismatch / physically_unreachable / unclaimed。
    Issue #5935 增 broadcast_disabled；定向语境（require_broadcast=False）不产生该桶。
    广播池（broadcast=True，或带服务端挑单标记的广播回池任务）在 unclaimed 桶由
    服务端挑单/回队退避接管并返回 recovered；定向池直接按归因判死。
    """
    from datetime import datetime, timezone
    _names = []
    _engine_details = []
    _facts_cache = {}
    for _eid in engine_ids:
        _facts = None
        _name = ""
        try:
            _facts = _engine_facts(c, _eid, pool_tag, repo_key, task_user_id,
                                   require_broadcast=require_broadcast)
            _name = (_facts or {}).get("name") or ""
        except Exception:
            _facts = None
        _facts_cache[int(_eid)] = _facts
        if not _name:
            try:
                c.execute("SELECT name FROM agent_runtimes WHERE id=?", (int(_eid),))
                _r = c.fetchone()
                if _r and _r[0]:
                    _name = _r[0]
            except Exception:
                log.debug("suppressed exception")
        if _name:
            _names.append(_name)
        try:
            _eid_bucket = _classify_unclaimed_engine_reason(
                c, _eid, pool_tag, repo_key, task_user_id,
                require_broadcast=require_broadcast, facts=_facts)
        except Exception:
            _eid_bucket = "unclassified"
        _engine_details.append(
            _engine_failure_detail(c, _eid, _name, _eid_bucket, _facts))
    _label = ', '.join(_names) or ', '.join(str(x) for x in engine_ids)
    _bucket = _classify_unclaimed_reason(c, engine_ids, pool_tag,
                                         repo_key=repo_key, task_user_id=task_user_id,
                                         require_broadcast=require_broadcast,
                                         facts_cache=_facts_cache)
    if _bucket == "tag_map_empty":
        _record_task_pool_tag_empty(pool_tag, repo_key, _bucket)
    # 广播池 unclaimed 宽限用尽 → 服务端挑单/回队退避，而非直接终态 failed。
    # 只在「池内引擎空闲（unclaimed）」桶接管；all_busy/capability_mismatch/
    # physically_unreachable/broadcast_disabled 与环境侧无可用引擎仍按既有口径失败。
    if _bucket == "unclaimed" and _UNCLAIMED_REQUEUE_ENABLED:
        _recover_broadcast = bool(broadcast)
        if not _recover_broadcast:
            _recover_broadcast = (
                _UNCLAIMED_SERVER_PICK_MARKER in (_read_task_errors(c, task_id) or ""))
        if _recover_broadcast and _broadcast_unclaimed_recover(
                c, task_id, "id", engine_ids, pool_tag or "", repo_key,
                task_user_id, require_broadcast=(require_broadcast or not broadcast),
                facts_cache=_facts_cache):
            return "recovered"
    _bucket_text = _UNCLAIMED_REASON_TEXT.get(_bucket, _bucket)
    if explicit and _bucket == "unclaimed":
        _bucket_text = "指定引擎集合内引擎空闲但无 claimer 认领（unclaimed）"
    if explicit and _bucket == "tag_map_empty":
        _bucket_text = "指定引擎集合内没有任何引擎具备该标签能力（tag_map_empty）"
    if explicit and _bucket == "broadcast_disabled":
        _bucket_text = (
            "指定引擎集合内引擎均已关闭广播（broadcast_enabled=0），集合仍可被这些引擎认领"
            "但未被认领（broadcast_disabled）")
    _lead = (f"指定引擎集合（{len(engine_ids)} 台）" if explicit
             else f"绑定的 {len(engine_ids)} 台引擎")
    _reason = (f"{_lead}（{_label}）在 {waited_seconds}s 内未被认领，"
               f"原因={_bucket_text}，任务停止派发"
               f"{'，标签=' + pool_tag if pool_tag else ''}（Issue #3635 排队超时安全网）")
    if _bucket == "broadcast_disabled":
        _reason += ("；请打开这些引擎的广播开关（broadcast_enabled=1）、改绑参与广播的引擎，"
                    "或确认集合内引擎的 claimer 是否在拉取")
    if note:
        _reason += f"；{note}"
    _failure_info = {
        "error_type": "UnclaimedError", "phase": "claim",
        "error_code": _bucket, "retryable": False,
        "suggested_action": ("enable_broadcast_or_check_claimer"
                             if explicit else "enable_broadcast_or_rebind")
        if _bucket == "broadcast_disabled" else "manual_intervention",
        "engines": _engine_details,
    }
    _fail_task_with_reason(c, task_id, _reason, "",
                           log_msg=f"task {task_id} failed: bound engines {engine_ids} never claimed "
                                   f"within {waited_seconds}s ({_bucket}, Issue #1487)",
                           failure_info=_failure_info)


def _fail_task_pool_unhealthy(c, task_id: str, engine_ids: list, waited_seconds: int,
                              explicit: bool = False):
    _names = []
    _engine_details = []
    try:
        from src.domains.runtime.engine.health_scorer import is_healthy as _is_healthy
    except Exception:
        _is_healthy = None
    for _eid in engine_ids:
        _name = ""
        try:
            c.execute("SELECT name FROM agent_runtimes WHERE id=?", (int(_eid),))
            _r = c.fetchone()
            if _r and _r[0]:
                _name = _r[0]
        except Exception:
            pass
        if _name:
            _names.append(_name)
        if _is_healthy is not None:
            try:
                _health_bucket = "healthy" if _is_healthy(int(_eid)) else "unhealthy"
            except Exception:
                _health_bucket = "unknown"
        else:
            _health_bucket = "unknown"
        _engine_details.append(
            _engine_failure_detail(c, _eid, _name, _health_bucket, None))
    _name_str = ', '.join(_names) or ', '.join(str(x) for x in engine_ids)
    _lead = (f"指定引擎集合（{len(engine_ids)} 台）不可用"
             if explicit else f"绑定的 {len(engine_ids)} 台引擎")
    _reason = (f"{_lead}（{_name_str}）在线但健康分不足，"
               f"等待 {waited_seconds}s 未恢复，任务停止派发（grape#253）")
    _failure_info = {
        "error_type": "UnhealthyError", "phase": "claim",
        "error_code": "unhealthy", "retryable": False,
        "suggested_action": "manual_intervention",
        "engines": _engine_details,
    }
    _fail_task_with_reason(
        c, task_id, _reason, "",
        log_msg=f"task {task_id} failed: pool engines {engine_ids} unhealthy "
                f"after {waited_seconds}s wait (grape#253)",
        failure_info=_failure_info)


def _check_pool_has_healthy(engine_ids: list) -> bool:
    try:
        from src.domains.runtime.engine.health_scorer import is_healthy as _is_engine_healthy
    except Exception:
        return True
    for eid in engine_ids:
        try:
            if _is_engine_healthy(eid):
                return True
        except Exception:
            continue
    return False


def get_execution_mode() -> str:
    _m = os.environ.get("DEVOPS_EXECUTION_MODE", "")
    if _m:
        return _m
    try:
        from src.domains.mgmt.public import get_meta_value
        _m = get_meta_value("execution_mode") or ""
    except Exception:
        pass
    return _m or _DEFAULT_MODE


def set_execution_mode(mode: str):
    try:
        from src.domains.mgmt.public import set_meta_value
        set_meta_value("execution_mode", mode)
        log.info(f"execution_mode set to {mode}")
    except Exception as e:
        log.warning(f"set_execution_mode failed: {e}")


def runtime_credential_id(runtime_id: int):
    if not runtime_id:
        return None
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT credential_id FROM agent_runtimes WHERE id=?", (runtime_id,))
            row = c.fetchone()
        return (row[0] or 0) if row else None
    except Exception:
        return None


_RUNTIME_STALE_SECONDS = int(os.environ.get("RUNTIME_STALE_SECONDS", "100"))

from src.kernel.config import get_task_recover_stale_seconds as _get_recover_stale_cfg
_TASK_RECOVER_STALE_SECONDS = _get_recover_stale_cfg()


def _parse_reap_task_env(raw, task_id: str = "") -> dict | None:
    if isinstance(raw, dict):
        return raw or None
    if not raw or not isinstance(raw, str):
        return None
    try:
        from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
        env = decrypt_env_extra(raw, task_id=task_id, plaintext_policy="report")
        return env if isinstance(env, dict) and env else None
    except Exception as e:
        log.warning(f"reap_stale_runtimes: decrypt env_extra failed "
                    f"task={task_id}: {e}")
        return None


def _recover_cutoff_for_agent(agent_type: str,
                              task_env: dict | None = None) -> str:
    _grace = max(_TASK_RECOVER_STALE_SECONDS - _WORKER_TASK_TIMEOUT_DEFAULT, 0)
    try:
        from src.domains.runtime.engine.timeout_policy import resolve_policy
        _at = (agent_type or "").strip().lower()
        _task: dict = {"agent_type": _at, "skill": _at}
        if isinstance(task_env, dict) and task_env:
            _task["env"] = {str(k): str(v) for k, v in task_env.items()
                            if v is not None}
        _policy = resolve_policy(task=_task)
        _to = float(_policy["task_timeout"])
        return (datetime.now(timezone.utc) - timedelta(seconds=_to + _grace)).isoformat()
    except Exception:
        return (datetime.now(timezone.utc) - timedelta(seconds=_TASK_RECOVER_STALE_SECONDS)).isoformat()

from src.kernel.config import get_runtime_task_timeout as _get_runtime_task_timeout_cfg
_WORKER_TASK_TIMEOUT_DEFAULT = _get_runtime_task_timeout_cfg()
if _TASK_RECOVER_STALE_SECONDS < _WORKER_TASK_TIMEOUT_DEFAULT:
    log.warning(
        f"Config coupling risk: TASK_RECOVER_STALE_SECONDS={_TASK_RECOVER_STALE_SECONDS}s < "
        f"RUNTIME_TASK_TIMEOUT={_WORKER_TASK_TIMEOUT_DEFAULT}s — running tasks may be re-dispatched "
        f"before worker local timeout, causing double execution (Issue #259)"
    )


def _runtime_timeout_env_kv() -> dict:
    return {}


def _remote_runtime_ready(runtime_id: int) -> bool:
    try:
        from src.domains.runtime.engine.health import parse_dt
        now = time.time()
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT status, last_seen_at, credential_id FROM agent_runtimes WHERE id=?", (runtime_id,))
            row = c.fetchone()
        if not row:
            return False
        engine_status, last_seen_at, cid = row
        if (engine_status or "") != "online":
            return False
        ts = parse_dt(last_seen_at)
        if ts is not None and now - ts > _RUNTIME_STALE_SECONDS:
            return False
        if cid:
            with db_lock:
                c = _rt_db.cursor()
                c.execute("SELECT status FROM runtime_credentials WHERE id=?", (cid,))
                cred = c.fetchone()
            if cred and cred[0] != "active":
                return False
        return True
    except Exception as e:
        log.warning(f"runtime_execution_kind: health check failed: {e}")
        return False


def _runtime_claimable_reason_locked(c, runtime_id: int) -> str:
    try:
        c.execute("SELECT status, healthy, probe_status, last_seen_at, credential_id, installed "
                  "FROM agent_runtimes WHERE id=?", (int(runtime_id or 0),))
        r = c.fetchone()
    except Exception:
        return "engine_not_found"
    if not r:
        return "engine_not_found"
    from src.domains.runtime.engine.health import (
        engine_health_ok as _health_ok_fn,
        is_upgrading_status as _is_upgrading_status,
        upgrading_claim_block_reason as _upgrading_block_reason,
    )
    if r[4]:
        _uc_block = _upgrading_block_reason(r[0], r[3],
                                            stale_seconds=_RUNTIME_STALE_SECONDS)
        if _uc_block:
            return _uc_block
    elif _is_upgrading_status(r[0]):
        return "upgrading"
    if not _health_ok_fn(r[4] or 0, r[0], r[1], r[5], r[3],
                         stale_seconds=_RUNTIME_STALE_SECONDS):
        return _claim_reject_reason(r[2] or "", r[4] or 0, r[5], r[1])
    _probe = (r[2] or "").strip().lower()
    from src.domains.runtime.engine.health import probe_status_allows_claim as _allows_claim2
    if (r[4] or 0) and not _allows_claim2(_probe):
        return _claim_reject_reason(_probe, r[4] or 0, r[5], r[1])
    try:
        from src.domains.runtime.engine import backend_health as _bh4742
        if not _bh4742.claim_allowed(int(runtime_id or 0), cursor=c):
            return "backend_blocked"
    except Exception as _swallow_e:
        log.warning(f"_runtime_claimable_reason_locked: swallowed exception: {_swallow_e}")
        _record_swallowed("service._runtime_claimable_reason_locked")
    if r[4]:
        try:
            c.execute("SELECT status FROM runtime_credentials WHERE id=?", (r[4],))
            cred = c.fetchone()
            if cred and (cred[0] or "") != "active":
                return "credential_inactive"
        except Exception as _swallow_e:
            log.warning(f"_runtime_claimable_reason_locked: swallowed exception: {_swallow_e}")
            _record_swallowed("service._runtime_claimable_reason_locked")
    return ""


def chat_target_claimable_reason(runtime_id: int) -> str:
    with db_lock:
        return _runtime_claimable_reason_locked(_rt_db.cursor(), runtime_id)


def runtime_execution_kind(runtime_id: int, credential_id=None) -> str:
    mode = get_execution_mode()
    if mode != EXEC_MODE_AUTO:
        if mode == "queue_local":
            return EXEC_MODE_DIRECT
        return mode
    cid = runtime_credential_id(runtime_id) if credential_id is None else credential_id
    if cid is None:
        return EXEC_MODE_DIRECT
    if cid > 0:
        if _remote_runtime_ready(runtime_id):
            return EXEC_MODE_REMOTE
        log.warning(f"runtime_execution_kind: runtime_id={runtime_id} 远端引擎不可用，降级本机 direct")
        return EXEC_MODE_DIRECT
    return EXEC_MODE_DIRECT

_TASK_COLUMNS = (
    "id, agent_session_id, runtime_id, event_seq, issue_id, repo_key, agent_type, skill, "
    "skill_id, skill_allow_user, "
    "prompt, cwd, runtime_session_id, event_type, account, user_id, repo_gitcode_token, "
    "user_gitcode_token, "
    "env_extra, skill_files, server_url, sandbox_server_url, issue_session_id, project_info_files, project_info_meta, "
    "knowledge_files, project_info_file_urls, knowledge_file_urls, attachments, attempts, pool_agent_type, affinity_runtime_id, pool_tag, pool_engine_ids, "
    "pool_engine_uids, pool_selector, engine_uid, engine_name_snapshot, "
    "pool_engine_source, pool_explicit, engine_priorities, "
    "status, stream_ended, self_reported, pending_since, "
    "exit_code, result_text, errors, stderr, "
    "usage_json, started_at, completed_at, created_at, "
    "trace_context, "
    "event_seq_unmapped, "
    "sandbox_local_seq, seq_domain_mismatch"
)

from src.kernel.task_states import (
    ACTIVE_TASK_STATUSES,
    TERMINAL_TASK_STATUSES,
)

TASK_TERMINAL_STATUSES = TERMINAL_TASK_STATUSES
TASK_ACTIVE_STATUSES = ACTIVE_TASK_STATUSES
TASK_PENDING_SELF_REPORT = "pending_self_report"
from src.domains.runtime.engine.worker_capacity import (  # noqa: E402
    SLOT_OCCUPYING_STATUSES as _SLOT_OCCUPYING_STATUSES,
    worker_verdict as _worker_verdict,
)
TASK_TIMEOUT_FAILED = "timeout_failed"
TASK_BLOCKED = "blocked"

_TASK_COLUMNS_LIST = [c.strip() for c in _TASK_COLUMNS.split(",")]
_STATUS_VIEW_COLUMNS = (
    "id", "status", "result_text", "exit_code", "errors",
    "created_at", "started_at", "completed_at",
)

_TASK_SIGNAL_COLUMNS = ("stream_ended", "self_reported")

_TABLE_COLS_CACHE: dict = {}
_TABLE_COLS_CACHE_DB_ID = id(db)


_pool_skip_log_cache: dict = {}
_POOL_SKIP_LOG_INTERVAL = 60.0


def _log_pool_skip_once(task_id, runtime_id: int, allowed):
    key = (task_id, runtime_id)
    now = time.time()
    try:
        if _pool_skip_log_cache.get(key, 0.0) + _POOL_SKIP_LOG_INTERVAL > now:
            return
    except Exception:
        pass
    _pool_skip_log_cache[key] = now
    if len(_pool_skip_log_cache) > 1000:
        _stale = [k for k, v in _pool_skip_log_cache.items() if v + _POOL_SKIP_LOG_INTERVAL < now]
        for k in _stale:
            _pool_skip_log_cache.pop(k, None)
    log.info(f"claim pool filter: engine {runtime_id} not in pool_engine_ids={allowed} "
             f"of task {task_id}, skip (Issue #605)")


_claim_reject_log_cache: dict = {}
_CLAIM_REJECT_LOG_WINDOW_DEFAULT = 600.0


def _claim_reject_window_s() -> float:
    try:
        _w = float(os.environ.get("CLAIM_REJECT_LOG_WINDOW_S", "") or _CLAIM_REJECT_LOG_WINDOW_DEFAULT)
    except Exception:
        return _CLAIM_REJECT_LOG_WINDOW_DEFAULT
    return _w if _w >= 1.0 else _CLAIM_REJECT_LOG_WINDOW_DEFAULT


def _claim_reject_reason(probe_status: str, credential_id: int, installed, healthy,
                         backend_status: str = "", cooldown_gate_passed: bool = False,
                         sandbox_capacity_full: bool = False) -> str:
    if sandbox_capacity_full:
        return "sandbox_capacity"
    _ps = (probe_status or "").strip().lower()
    _bs = (backend_status or "").strip().lower()
    if _ps in ("spawn_failed",):
        return "spawn_failed"
    if _ps in ("failed", "fail"):
        return "probe_failed"
    if _ps == "degraded" and not (credential_id or 0):
        return "degraded_denied"
    if _ps == "model_unreachable":
        return "model_unreachable"
    if _bs in ("degraded", "unavailable"):
        return "backend_degraded" if (_bs == "degraded" and not cooldown_gate_passed) else f"backend_{_bs}"
    if _ps == "pending":
        return "probe_pending"
    if not (credential_id or 0) and not installed:
        return "not_installed"
    if healthy is not None and not bool(healthy):
        return "unhealthy"
    return "no_executor"


def _log_claim_reject_throttled(runtime_id: int, reason: str, detail: str = "") -> None:
    key = (int(runtime_id or 0), str(reason or "unknown"))
    now = time.time()
    window = _claim_reject_window_s()
    ent = _claim_reject_log_cache.get(key)
    if ent is None or (now - float(ent.get("ts") or 0.0)) >= window:
        suppressed = int((ent or {}).get("suppressed") or 0)
        _claim_reject_log_cache[key] = {"ts": now, "suppressed": 0}
        _tail = f", suppressed={suppressed} in last {int(window)}s" if suppressed else ""
        if key[1] == "sandbox_capacity":
            log.warning(f"claim_by_tag: runtime={key[0]} sandbox capacity full "
                        f"(reason={key[1]}{_tail}){detail}, skip claiming")
        else:
            log.warning(f"claim_by_tag: runtime={key[0]} has no verified executor "
                        f"(reason={key[1]}{_tail}){detail}, skip claiming")
    else:
        ent["suppressed"] = int(ent.get("suppressed") or 0) + 1
    if len(_claim_reject_log_cache) > 1000:
        _stale = [k for k, v in _claim_reject_log_cache.items()
                  if float(v.get("ts") or 0.0) + window < now]
        for k in _stale:
            _claim_reject_log_cache.pop(k, None)


def _note_claim_gate_open(runtime_id: int, probe_status: str = "") -> None:
    _ps = (probe_status or "").strip().lower()
    if _ps == "degraded":
        try:
            from src.kernel.claim_metrics import record_degraded as _rec_deg
            _rec_deg(runtime_id, "soft_probe_fail")
        except Exception:
            pass
    _keys = [k for k in list(_claim_reject_log_cache.keys())
             if k[0] == int(runtime_id or 0) and k[1] != "sandbox_capacity"]
    for _k in _keys:
        _st = _claim_reject_log_cache.pop(_k, None) or {}
        if int(_st.get("suppressed") or 0) > 0:
            log.info(f"claim_by_tag: runtime={_k[0]} claim gate recovered "
                     f"(reason={_k[1]}, suppressed={int(_st.get('suppressed') or 0)})")


def _engine_claim_capacity_state(cursor, runtime_id: int,
                                capacity_cache: dict | None = None,
                                runtime_row: tuple | None = None) -> tuple[bool, str, str]:
    if runtime_row is not None:
        row = runtime_row
    else:
        try:
            row = cursor.execute(
                "SELECT COALESCE(runtime_type,''), COALESCE(runtime_info,'{}') "
                "FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
        except Exception:
            return False, "", ""
    if not row:
        return False, "", ""
    try:
        from src.domains.runtime.engine import sandbox_capacity as _sc
        provider_id = _sc.provider_id_of(row[1])
        if capacity_cache is not None and provider_id and provider_id in capacity_cache:
            blocked, detail = capacity_cache[provider_id]
            return bool(blocked), detail, provider_id
        blocked, detail = _sc.claim_capacity_block(runtime_id, row[0], row[1])
        if capacity_cache is not None and provider_id:
            capacity_cache[provider_id] = (bool(blocked), detail)
        return bool(blocked), detail, provider_id
    except Exception as _e:
        log.warning(f"claim capacity gate failed for runtime {runtime_id}: {_e}")
        return False, "", ""


def _claim_capacity_gate(cursor, runtime_id: int) -> bool:
    blocked, detail, provider_id = _engine_claim_capacity_state(cursor, runtime_id)
    if not blocked:
        return False
    try:
        from src.domains.runtime.engine import sandbox_queue as _sq
        _sq.note_blocked_queue_long(cursor, runtime_id)
    except Exception as _lq:
        log.warning(f"claim capacity gate: queued-long check failed for runtime {runtime_id}: {_lq}")
    try:
        _reason = _claim_reject_reason("", 0, True, True, sandbox_capacity_full=True)
        from src.kernel.claim_metrics import record_rejected as _rec_rej
        _rec_rej(runtime_id, _reason)
        try:
            from src.domains.runtime.engine import sandbox_capacity as _sc
            _sc.note_capacity_rejection(provider_id, runtime_id, detail)
        except Exception as _nr:
            log.debug(f"claim capacity rejection note failed for {runtime_id}: {_nr}")
        _log_claim_reject_throttled(runtime_id, _reason, detail=f", {detail}")
    except Exception as _e:
        log.warning(f"claim capacity gate metric failed for runtime {runtime_id}: {_e}")
    return True


def _claim_park_fragment(cursor, alias: str = "") -> tuple[str, tuple]:
    try:
        from src.domains.runtime.engine import sandbox_queue as _sq_park
        return _sq_park.claim_park_filter(cursor, alias=alias)
    except Exception as _e:
        log.debug(f"claim park filter unavailable: {_e}")
        return "", ()


def _pool_filter_allows_uid(c, task_id: str, runtime_id: int) -> bool:
    try:
        row = c.execute(
            "SELECT pool_engine_uids FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        uids_raw = (row[0] or "") if row else ""
        if not uids_raw:
            return False
        allowed_uids = json.loads(uids_raw)
        if not isinstance(allowed_uids, list) or not allowed_uids:
            return False
        urow = c.execute(
            "SELECT engine_uid FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
        uid = (urow[0] or "").strip().lower() if urow else ""
        return bool(uid) and uid in [str(u or "").strip().lower() for u in allowed_uids]
    except Exception:
        return False


def _selector_blocks_with_tags(raw: str, tags) -> bool:
    if not raw:
        return False
    try:
        sel = json.loads(raw)
        if not isinstance(sel, dict) or not (sel.get("tags") or []):
            return False
        from src.domains.runtime.engine.engine_select import _selector_match
        return not _selector_match(sel, tags)
    except Exception:
        return False


def _selector_guard_blocks(c, task_id: str, runtime_id: int) -> bool:
    try:
        row = c.execute("SELECT pool_selector FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        raw = (row[0] or "") if row else ""
        if not raw:
            return False
        from src.domains.runtime.engine.agent_tags import load_engine_tags
        tags = load_engine_tags(c, runtime_id) or set()
        blocked = _selector_blocks_with_tags(raw, tags)
        if blocked:
            log.info(f"claim guard [selector]: engine {runtime_id} "
                     f"tags={sorted(t for t in tags if ':' in t)} mismatch "
                     f"pool_selector={raw} of task {task_id}, skip (Issue #1208)")
        return blocked
    except Exception as e:
        log.warning(f"claim guard [selector] check failed for task {task_id}: {e}")
        return False


_DISK_SKIP_LOG_INTERVAL = 60.0
_disk_skip_log_cache: dict = {}

_DEFAULT_MIN_DISK_AVAIL_BYTES = 2 * 1024 ** 3
_DEFAULT_MIN_INODE_AVAIL = 1000
_DEFAULT_DISK_STALE_SECONDS = 120


def _disk_guard_config() -> dict:
    def _int(name: str, default: int, minimum: int = 0) -> int:
        raw = (os.environ.get(name) or "").strip()
        if not raw:
            return default
        try:
            return max(minimum, int(float(raw)))
        except (TypeError, ValueError):
            return default

    return {
        "min_avail": _int("RUNTIME_CLAIM_MIN_DISK_AVAIL_BYTES",
                          _DEFAULT_MIN_DISK_AVAIL_BYTES),
        "min_inode": _int("RUNTIME_CLAIM_MIN_INODE_AVAIL", _DEFAULT_MIN_INODE_AVAIL),
        "stale": _int("RUNTIME_DISK_REPORT_STALE_SECONDS",
                      _DEFAULT_DISK_STALE_SECONDS, minimum=1),
    }


def _parse_disk_reported_at(raw) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _disk_guard_decision(c, task_id: str, runtime_id: int):
    row = c.execute(
        "SELECT rc.name, rc.disk_avail_bytes, rc.disk_total_bytes, rc.disk_inode_avail,"
        " rc.disk_inode_total, rc.disk_reported_at, rc.disk_pressure_state"
        " FROM agent_runtimes ar JOIN runtime_credentials rc"
        " ON rc.id=ar.credential_id WHERE ar.id=?", (runtime_id,)).fetchone()
    if not row:
        return None
    name, avail, _total, inode_avail, inode_total, reported, pressure = row
    host = str(name or "").strip() or "unknown"
    if str(pressure or "").strip().lower() == "cleanup_failed":
        return ("cleanup_failed", host, True)
    if avail is None:
        return None
    cfg = _disk_guard_config()
    reported_ts = _parse_disk_reported_at(reported)
    now_ts = time.time()
    if reported_ts is None or (now_ts - reported_ts) > cfg["stale"]:
        return ("stale", host, False)
    try:
        avail_i = int(avail)
    except (TypeError, ValueError):
        return None
    if avail_i < cfg["min_avail"]:
        return ("low_avail", host, True)
    try:
        if inode_avail is not None and inode_total is not None and int(inode_total) > 0:
            if int(inode_avail) < cfg["min_inode"]:
                return ("low_inode", host, True)
    except (TypeError, ValueError):
        pass
    return None


def _log_disk_skip_once(task_id, runtime_id: int, reason: str, host: str,
                        blocking: bool):
    key = (task_id, runtime_id, reason)
    now = time.time()
    try:
        if _disk_skip_log_cache.get(key, 0.0) + _DISK_SKIP_LOG_INTERVAL > now:
            return
    except Exception:
        pass
    _disk_skip_log_cache[key] = now
    if len(_disk_skip_log_cache) > 1000:
        _stale = [k for k, v in _disk_skip_log_cache.items()
                  if v + _DISK_SKIP_LOG_INTERVAL < now]
        for k in _stale:
            _disk_skip_log_cache.pop(k, None)
    msg = (f"claim guard [disk]: engine {runtime_id}({host}) reason={reason} "
           f"task {task_id} " + ("reject" if blocking else "fail-open (Issue #4374)"))
    if blocking:
        log.info(msg)
    else:
        log.debug(msg)


def _note_disk_decision(task_id: str, runtime_id: int, decision) -> bool:
    if not decision:
        return False
    reason, host, blocking = decision
    try:
        from src.kernel.claim_disk_metrics import observe_skip as _observe_skip
        _observe_skip(host=host, reason=reason)
    except Exception:
        pass
    _log_disk_skip_once(task_id, runtime_id, reason, host, blocking)
    return bool(blocking)


def _disk_guard_blocks(c, task_id: str, runtime_id: int) -> bool:
    try:
        return _note_disk_decision(
            task_id, runtime_id, _disk_guard_decision(c, task_id, runtime_id))
    except Exception as e:
        log.debug(f"claim guard [disk] check failed for task {task_id}: {e}")
        return False


def _check_pool_selector_reachable(selector: dict, tag: str, repo_key: str = "",
                                   task_user_id: int = 0,
                                   repo_set_cache: dict | None = None) -> bool:
    if not selector or not (selector.get("tags") or []):
        return False
    from src.domains.runtime.engine.engine_select import _selector_match
    from src.domains.runtime.engine.agent_tags import load_engine_tags
    try:
        with _stale_read_cursor() as c:
            c.execute("SELECT id, status, healthy, probe_status, last_seen_at, credential_id "
                      "FROM agent_runtimes")
            if repo_set_cache is None:
                repo_set_cache = {}
            from src.domains.runtime.engine.health import probe_status_allows_claim as _probe_allows_claim
            for rid, status, healthy, probe, last_seen, cred_id in c.fetchall():
                if (status or "") != "online":
                    continue
                _ls = last_seen or ""
                if _ls:
                    from src.domains.runtime.engine.health import parse_dt as _parse_dt
                    _ts = _parse_dt(_ls)
                    if _ts is not None and time.time() - _ts > _RUNTIME_STALE_SECONDS:
                        continue
                else:
                    continue
                if (healthy if healthy is not None else 0) != 1:
                    continue
                if not _probe_allows_claim(probe):
                    if not ((probe or "") == "degraded" and not (cred_id or 0)):
                        continue
                try:
                    from src.domains.runtime.engine import backend_health as _bh_sel
                    if not _bh_sel.claim_allowed(rid, cursor=c):
                        continue
                except Exception as _swallow_e:
                    log.warning(f"_check_pool_selector_reachable: swallowed exception: {_swallow_e}")
                    _record_swallowed("service._check_pool_selector_reachable")
                if not _selector_match(selector, load_engine_tags(c, rid)):
                    continue
                c.execute("SELECT 1 FROM engine_capabilities WHERE runtime_id=? AND enabled=1 "
                          "AND (tag=? OR tag='all') LIMIT 1", (rid, tag))
                if not c.fetchone():
                    continue
                if not _engine_scope_ok(c, rid, repo_key=repo_key, task_user_id=task_user_id,
                                        repo_set_cache=repo_set_cache):
                    continue
                return True
    except Exception as e:
        log.warning(f"_check_pool_selector_reachable failed: {e}")
    return False


def _selector_candidate_engine_ids(selector: dict, tag: str, repo_key: str = "",
                                   task_user_id: int = 0,
                                   repo_sets: dict | None = None) -> list:
    from src.domains.runtime.engine.engine_select import selector_candidate_engines
    _matched, _ = selector_candidate_engines(
        selector, tag or "", repo_key=repo_key, user_id=task_user_id,
        repo_sets=repo_sets)
    return [m.get("runtime_id") for m in _matched if m.get("runtime_id")]


def _classify_selector_unclaimed_reason(c, selector: dict, tag: str, repo_key: str = "",
                                        task_user_id: int = 0,
                                        repo_sets: dict | None = None) -> str:
    _ids = _selector_candidate_engine_ids(
        selector, tag or "", repo_key=repo_key, task_user_id=task_user_id,
        repo_sets=repo_sets)
    return _classify_unclaimed_reason(
        c, _ids, tag or "", repo_key=repo_key, task_user_id=task_user_id)


def _pool_tag_capability_empty(c, tag: str) -> bool:
    _tag = (tag or "").strip()
    if not _tag:
        return False
    try:
        c.execute("SELECT COUNT(*) FROM engine_capabilities WHERE enabled=1")
        _row = c.fetchone()
        if int((_row[0] if _row else 0) or 0) <= 0:
            return False
        c.execute("SELECT 1 FROM engine_capabilities ec "
                  "JOIN agent_runtimes ar ON ar.id = ec.runtime_id "
                  "WHERE ec.enabled=1 AND (ec.tag=? OR ec.tag='all') LIMIT 1", (_tag,))
        return c.fetchone() is None
    except Exception as e:
        log.debug(f"_pool_tag_capability_empty probe failed tag={_tag}: {e}")
        return False


def _fail_task_selector(c, task_id: str, reason: str):
    from datetime import datetime, timezone
    _now = datetime.now(timezone.utc).isoformat()
    try:
        c.execute(
            "UPDATE agent_tasks SET status='failed', result_text='', errors=?, "
            "completed_at=?, stream_ended=1, exit_code=COALESCE(exit_code, 1) "
            "WHERE id=? AND status='queued'",
            (reason, _now, task_id))
        if c.rowcount:
            db.commit()
            log.warning(f"task {task_id} failed: selector dead-end (Issue #1208): {reason}")
            c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
            _es = c.fetchone()
            if _es and _es[0]:
                _sync_event_failed(_es[0], reason, completed_at=_now)
    except Exception as _e:
        log.warning(f"_fail_task_selector failed for task {task_id}: {_e}")
        try:
            db.rollback()
        except Exception as _swallow_e:
            log.warning(f"_fail_task_selector: swallowed exception: {_swallow_e}")
            _record_swallowed("service._fail_task_selector")


def _table_columns_if_cached(table: str):
    from src.kernel import db_registry as _dbr
    if (id(db), _dbr.uses_own_dsn("runtime")) != _TABLE_COLS_CACHE_DB_ID:
        return None
    return _TABLE_COLS_CACHE.get(table)


def _table_columns(table: str) -> set:
    global _TABLE_COLS_CACHE_DB_ID
    from src.kernel import db_registry as _dbr
    _cache_key = (id(db), _dbr.uses_own_dsn("runtime"))
    if _cache_key != _TABLE_COLS_CACHE_DB_ID:
        _TABLE_COLS_CACHE.clear()
        _TABLE_COLS_CACHE_DB_ID = _cache_key
    _cached = _TABLE_COLS_CACHE.get(table)
    if _cached is not None:
        return _cached
    try:
        _cur = _rt_db.cursor()
        try:
            _cur.execute(f"SHOW COLUMNS FROM {table}")
            _rows = _cur.fetchall()
            _col = {r[0] for r in _rows}
        except Exception:
            _cur.execute(f"PRAGMA table_info({table})")
            _rows = _cur.fetchall()
            _col = {r[1] for r in _rows}
    except Exception:
        _col = set()
    if _col:
        _TABLE_COLS_CACHE[table] = _col
    return _col


def _row_to_dict(row):
    return dict(zip(_TASK_COLUMNS_LIST, row))


def task_skill_allow_user(task: dict | None) -> bool:
    if not task:
        return False
    val = task.get("skill_allow_user")
    if val is None:
        return False
    try:
        return int(val) != 0
    except (TypeError, ValueError):
        return str(val).strip().lower() not in ("", "0", "false", "none")


def _pack_skill_dir(skill_name, skill_path):
    import os as _os
    files = {}
    base = _os.path.dirname(skill_path) if skill_path else ""
    if not base or not _os.path.isdir(base):
        return {skill_name: {}}
    for root, _dirs, names in _os.walk(base):
        for n in names:
            full = _os.path.join(root, n)
            rel = _os.path.relpath(full, base).replace("\\", "/")
            try:
                with open(full, "r", encoding="utf-8", newline="") as f:
                    files[rel] = f.read()
            except Exception:
                pass
    return {skill_name: files}


def _skill_files_from_zip(zip_bytes: bytes, skill_name: str) -> dict:
    import io as _io
    import zipfile as _zf
    files = {}
    try:
        with _zf.ZipFile(_io.BytesIO(zip_bytes)) as zf:
            sub = {}
            for info in zf.infolist():
                if info.is_dir():
                    continue
                parts = info.filename.split("/", 1)
                inner = parts[1] if len(parts) == 2 and parts[0] == skill_name else info.filename
                try:
                    sub[inner] = zf.read(info.filename).decode("utf-8")
                except Exception:
                    continue
            if sub:
                files[skill_name] = sub
    except Exception as e:
        log.warning(f"_skill_files_from_zip failed: {e}")
    return files


def _encrypt_env_extra_for_write(env: dict) -> str:
    from src.domains.runtime.engine.env_extra_security import encrypt_env_extra
    return encrypt_env_extra(env)


ENV_EXTRA_REENCRYPT_BATCH_SIZE = 1000
ENV_EXTRA_REENCRYPT_MAX_BATCHES = 10
_ENV_EXTRA_FAILED_IDS_LOG_LIMIT = 20

_ENV_EXTRA_PLAINTEXT_WHERE = (
    "env_extra IS NOT NULL AND env_extra<>'' AND env_extra NOT LIKE 'enc:v1:%'")


def _reencrypt_env_extra_batch(*, limit: int = ENV_EXTRA_REENCRYPT_BATCH_SIZE,
                               last_id: str = "") -> dict:
    import json as _json

    from src.domains.runtime.engine.env_extra_security import (
        encrypt_env_extra, record_env_extra_plaintext, runtime_agent_tasks_write)
    healed, skipped, failed, failed_ids = 0, 0, 0, []
    rows: list = []
    with runtime_agent_tasks_write() as db:
        c = db.cursor()
        c.execute(
            "SELECT id, env_extra FROM agent_tasks WHERE " + _ENV_EXTRA_PLAINTEXT_WHERE +
            " AND id > ? ORDER BY id LIMIT ?",
            (last_id, int(limit)))
        rows = c.fetchall()
        for row_id, raw in rows:
            try:
                env = _json.loads(raw)
                if not isinstance(env, dict):
                    raise ValueError("env_extra 不是 JSON 对象")
                sealed = encrypt_env_extra(env)
                c.execute(
                    "UPDATE agent_tasks SET env_extra=? WHERE id=? "
                    "AND env_extra IS NOT NULL AND env_extra<>'' "
                    "AND env_extra NOT LIKE 'enc:v1:%' AND env_extra=?",
                    (sealed, row_id, raw))
                changed = (getattr(c, "rowcount", 0) or 0) > 0
            except Exception:
                failed += 1
                record_env_extra_plaintext("heal_failed")
                if len(failed_ids) < _ENV_EXTRA_FAILED_IDS_LOG_LIMIT:
                    failed_ids.append(str(row_id))
                continue
            if changed:
                healed += 1
                record_env_extra_plaintext("healed")
            else:
                skipped += 1
                record_env_extra_plaintext("heal_skipped")
        db.commit()
    return {
        "rows": len(rows),
        "healed": healed,
        "skipped": skipped,
        "failed": failed,
        "failed_ids": failed_ids,
        "last_id": str(rows[-1][0]) if rows else last_id,
    }


def _count_env_extra_plaintext_rows() -> int:
    from src.domains.runtime.engine.env_extra_security import runtime_agent_tasks_write
    with runtime_agent_tasks_write() as db:
        row = db.cursor().execute(
            "SELECT COUNT(*) FROM agent_tasks WHERE " + _ENV_EXTRA_PLAINTEXT_WHERE).fetchone()
    return int(row[0] or 0) if row else 0


def sweep_extend_running_session_tokens(*, ttl: int | None = None,
                                         limit: int = 500,
                                         window_factor: int = 2) -> dict:
    from src.kernel.auth_sdk.auth_token import SESSION_TOKEN_TTL, extend_session_token
    from src.kernel.ports import tokens as _tokens
    from src.domains.runtime.engine.env_extra_security import runtime_agent_tasks_write

    _ = limit
    _ttl = SESSION_TOKEN_TTL if ttl is None else int(ttl)
    _now0 = int(time.time())
    _interval = _env_int("GRAPE_TOKEN_EXTEND_INTERVAL_SECONDS", 600,
                         why="运行中会话 token 的续期轮询间隔")
    threshold = _now0 + max(60, int(window_factor) * _interval)
    try:
        with runtime_agent_tasks_write() as db:
            cur = db.cursor()
            cur.execute(
                "SELECT id FROM agent_tasks WHERE status IN ('running','dispatched')")
            running = [str(r[0]) for r in cur.fetchall() if r and r[0] is not None]
    except Exception as _re:
        log.warning(f"session token extend sweep: running set read failed: {_re}")
        return {"tasks": 0, "extended": 0, "failed": 0, "ttl": _ttl}
    if not running:
        return {"tasks": 0, "extended": 0, "failed": 0, "ttl": _ttl}
    targets: list[str] = []
    _seen: set[str] = set()
    try:
        for _i in range(0, len(running), 200):
            _part = running[_i:_i + 200]
            for _row in _tokens.session_token_list_expiring_for_keys(_part, threshold, now=_now0):
                _k = str(_row[0])
                if _k not in _seen:
                    _seen.add(_k)
                    targets.append(_k)
    except Exception as _le:
        log.warning(f"session token extend sweep: list expiring for keys failed: {_le}")
        return {"tasks": 0, "extended": 0, "failed": 0, "ttl": _ttl}
    extended = failed = 0
    for _key in targets:
        try:
            if extend_session_token(_key, ttl=_ttl):
                extended += 1
            else:
                failed += 1
        except Exception as _e:
            failed += 1
            log.warning(f"session token extend failed for session {_key}: {_e}")
    return {"tasks": len(targets), "extended": extended, "failed": failed, "ttl": _ttl}


def sweep_env_extra_plaintext_rows(
        *, batch_size: int = ENV_EXTRA_REENCRYPT_BATCH_SIZE,
        max_batches: int = ENV_EXTRA_REENCRYPT_MAX_BATCHES) -> dict:
    healed, skipped, failed, batches = 0, 0, 0, 0
    failed_ids: list[str] = []
    last_id = ""
    for _ in range(max(1, int(max_batches))):
        batch = _reencrypt_env_extra_batch(limit=batch_size, last_id=last_id)
        batches += 1
        healed += batch["healed"]
        skipped += batch.get("skipped", 0)
        failed += batch["failed"]
        for _fid in batch["failed_ids"]:
            if len(failed_ids) < _ENV_EXTRA_FAILED_IDS_LOG_LIMIT:
                failed_ids.append(_fid)
        if not batch["rows"]:
            break
        last_id = batch["last_id"]
    remaining = _count_env_extra_plaintext_rows()
    try:
        from src.domains.insight.observability import set_env_extra_plaintext_rows
        set_env_extra_plaintext_rows(remaining)
    except Exception as _obs_e:
        log.debug(f"sweep_env_extra_plaintext_rows: 指标刷新失败: {_obs_e}")
    if healed or skipped or failed or remaining:
        log.info(f"[4444-sweep] env_extra re-encrypt: healed={healed} heal_skipped={skipped} "
                 f"kept_failed={failed} batches={batches} remaining={remaining} "
                 f"failed_rows={failed_ids}")
    if failed:
        log.warning(f"[4444-sweep] env_extra 加密失败 {failed} 行，已保留原值（未置 NULL）: "
                    f"rows={failed_ids} —— 需人工介入（密钥/脏值），修好后下周期自动重试")
    return {"batches": batches, "healed": healed, "skipped": skipped, "failed": failed,
            "failed_ids": failed_ids, "remaining": remaining}


def _fn_migrate_env_extra_encryption() -> None:
    done, batches, failures = 0, 0, 0
    failed_ids: list[str] = []
    last_id = ""
    while True:
        batch = _reencrypt_env_extra_batch(limit=ENV_EXTRA_REENCRYPT_BATCH_SIZE,
                                           last_id=last_id)
        if not batch["rows"]:
            break
        done += batch["healed"]
        failures += batch["failed"]
        for _fid in batch["failed_ids"]:
            if len(failed_ids) < _ENV_EXTRA_FAILED_IDS_LOG_LIMIT:
                failed_ids.append(_fid)
        batches += 1
        last_id = batch["last_id"]
    if done or failures:
        log.info(f"[3770-migrate] env_extra encryption backfill: encrypted={done} "
                 f"kept_failed={failures} batches={batches}")
    if failures:
        log.warning(f"[3770-migrate] env_extra 加密失败 {failures} 行，已保留原值（未置 NULL）: "
                    f"rows={failed_ids} —— 需人工介入（密钥/脏值），修好后重跑 202611220003")


def _collect_server_env(user_id, account, agent_type: str = ""):
    from src.kernel.scene_custom_env import is_secret_name
    from src.domains.runtime.engine.env_extra_security import OAUTH_IDENTITY_PROVIDERS, is_env_secret_key
    _env_agent_type = (agent_type or "").strip().lower()
    env = {}
    if has_user_id(user_id):
        try:
            from src.domains.mgmt.public import get_credentials
            for c in get_credentials(user_id):
                provider = c.get("provider", "")
                cfg = c.get("config", {})
                if provider == "huawei_cloud":
                    if _env_agent_type == "sre":
                        if cfg.get("ak"):
                            env["HUAWEICLOUD_SDK_AK"] = str(cfg["ak"])
                        if cfg.get("sk"):
                            env["HUAWEICLOUD_SDK_SK"] = str(cfg["sk"])
                    continue
                if provider == "codearts":
                    if _env_agent_type == "sre":
                        if cfg.get("ak"):
                            env["CODEARTS_CLI_AK"] = str(cfg["ak"])
                        if cfg.get("sk"):
                            env["CODEARTS_CLI_SK"] = str(cfg["sk"])
                    continue
                if provider in OAUTH_IDENTITY_PROVIDERS or provider.startswith("plugin:"):
                    continue
                for k, v in cfg.items():
                    if is_env_secret_key(k):
                        continue
                    env[k.upper()] = str(v)
        except Exception:
            pass
    return env


_PROJECT_INFO_FILES = ("project-graph.md", "project-capabilities.md", ".metadata.json")


def load_project_info(repo_key: str) -> tuple[dict, dict]:
    if not repo_key:
        return {}, {}
    try:
        from src.kernel.config import WORKSPACE_DIR
        from src.kernel.repo_key import split_owner_repo
        from src.domains.runtime.project_info.builder import normalize_project_info_meta
        owner, rname = split_owner_repo(repo_key)

        try:
            from src.domains.runtime.storage import get_storage
            _storage = get_storage()
        except Exception:
            _storage = None
        if _storage is not None:
            files = {}
            from src.domains.mgmt import public as _mgmt_public_kb
            rows = _mgmt_public_kb.baseline_knowledge_files_any(repo_key)
            for fp, ok in rows:
                if fp and ok:
                    fname = os.path.basename(fp)
                    if fname in _PROJECT_INFO_FILES or fname == ".metadata.json":
                        try:
                            data = _storage.read_bytes(ok)
                            if data:
                                files[fname] = data.decode("utf-8", errors="replace")
                        except Exception:
                            continue
            if files:
                meta = {}
                if ".metadata.json" in files:
                    try:
                        meta = json.loads(files[".metadata.json"])
                    except Exception:
                        meta = {}
                meta = normalize_project_info_meta(meta, files)
                files[".metadata.json"] = json.dumps(meta, ensure_ascii=False)
                return files, meta

        from src.kernel.repo_key import workspace_repo_dir
        pi = os.path.join(workspace_repo_dir(repo_key), "project-info")
        if not os.path.isdir(pi):
            return {}, {}
        files = {}
        for rel in _PROJECT_INFO_FILES:
            p = os.path.join(pi, rel)
            if os.path.isfile(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        files[rel] = f.read()
                except Exception:
                    pass
        meta = {}
        mp = os.path.join(pi, ".metadata.json")
        if os.path.isfile(mp):
            try:
                with open(mp, "r", encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                meta = {}
        meta = normalize_project_info_meta(meta, files)
        if files:
            files[".metadata.json"] = json.dumps(meta, ensure_ascii=False)
        return files, meta
    except Exception as e:
        log.warning(f"load_project_info failed for {repo_key}: {e}")
        return {}, {}


def load_project_info_with_obs(repo_key: str) -> tuple[dict, dict]:
    if not repo_key:
        return {}, {}
    try:
        from src.kernel.config import WORKSPACE_DIR
        from src.kernel.repo_key import split_owner_repo
        from src.domains.runtime.project_info.builder import normalize_project_info_meta
        owner, rname = split_owner_repo(repo_key)

        try:
            from src.domains.runtime.storage import get_storage
            _storage = get_storage()
        except Exception:
            _storage = None
        if _storage is not None:
            files = {}
            from src.domains.mgmt import public as _mgmt_public_kb
            rows = _mgmt_public_kb.baseline_knowledge_files_any(repo_key)
            for fp, ok in rows:
                if fp and ok:
                    fname = os.path.basename(fp)
                    if fname in _PROJECT_INFO_FILES or fname == ".metadata.json":
                        try:
                            data = _storage.read_bytes(ok)
                            if data:
                                files[fname] = {"content": data.decode("utf-8", errors="replace"), "obs_key": ok}
                        except Exception:
                            continue
            if files:
                meta = {}
                if ".metadata.json" in files:
                    try:
                        meta = json.loads(files[".metadata.json"]["content"])
                    except Exception:
                        meta = {}
                meta = normalize_project_info_meta(meta, files)
                files[".metadata.json"] = {"content": json.dumps(meta, ensure_ascii=False), "obs_key": ""}
                return files, meta

        from src.kernel.repo_key import workspace_repo_dir
        pi = os.path.join(workspace_repo_dir(repo_key), "project-info")
        if not os.path.isdir(pi):
            return {}, {}
        files = {}
        for rel in _PROJECT_INFO_FILES:
            p = os.path.join(pi, rel)
            if os.path.isfile(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        files[rel] = {"content": f.read(), "obs_key": ""}
                except Exception:
                    pass
        meta = {}
        mp = os.path.join(pi, ".metadata.json")
        if os.path.isfile(mp):
            try:
                with open(mp, "r", encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                meta = {}
        meta = normalize_project_info_meta(meta, files)
        if files:
            files[".metadata.json"] = {"content": json.dumps(meta, ensure_ascii=False), "obs_key": ""}
        return files, meta
    except Exception as e:
        log.warning(f"load_project_info_with_obs failed for {repo_key}: {e}")
        return {}, {}


def warm_knowledge_cache(repo_key: str, agent_type: str = "", issue_id: str = "",
                         scene_id: str = "") -> dict:
    try:
        return collect_knowledge_files(repo_key, agent_type=agent_type, issue_id=issue_id,
                                       scene_id=scene_id)
    except Exception as e:
        log.warning(f"warm_knowledge_cache({repo_key}) failed: {e}")
        return {}


def collect_knowledge_files(repo_key: str, agent_type: str = "", issue_id: str = "",
                            scene_id: str = "") -> dict:
    from src.api.session_store import get_issue_scene
    from src.domains.mgmt.knowledge import member_files_pi, agent_knowledge_files

    _scene_id = scene_id
    if not _scene_id and issue_id:
        try:
            _scene_id, _ = get_issue_scene(repo_key, issue_id)
        except Exception:
            _scene_id = ""
    _inum = _issue_num(issue_id)

    _pif, _pim = load_project_info_with_obs(repo_key)

    try:
        for rel, meta in member_files_pi(repo_key, agent_type, _inum, _scene_id or "").items():
            _pif.setdefault(rel, meta)
    except Exception:
        pass

    _know = {}
    try:
        _know = agent_knowledge_files(repo_key, agent_type=agent_type, issue_num=_inum, scene_id=_scene_id or "")
    except Exception:
        pass

    try:
        from src.domains.mgmt.knowledge import knowledge_entry_limit, record_knowledge_truncation
        _limit = knowledge_entry_limit(repo_key)
        if _limit and len(_know) > _limit:
            record_knowledge_truncation(len(_know) - _limit, repo_key)
            _keep = list(_know.keys())[:_limit]
            _know = {k: _know[k] for k in _keep}
    except Exception:
        pass

    if issue_id and _inum:
        try:
            with _cursor_for("runtime") as _oc_c:
                _row = _oc_c.execute(
                    "SELECT org_context_snapshot_id FROM issue "
                    "WHERE repo_key=? AND issue_number=?",
                    (repo_key, _inum)).fetchone()
            _snap_id = str((_row or [""])[0] or "")
            if _snap_id and _snap_id != "0":
                from src.domains.mgmt import public as _mgmt_snap

                _snap_files, _snap_missing = _mgmt_snap.load_org_snapshot_files(_snap_id)
                for rel, content in (_snap_files or {}).items():
                    _know[rel] = {"content": content, "obs_key": ""}
                if _snap_missing and isinstance(_pim, dict):
                    _pim["context_missing"] = sorted(_snap_missing)
                    log.warning(
                        f"org-context snapshot partial: {len(_snap_missing)} manifest "
                        f"file(s) unreadable snapshot={_snap_id} repo={repo_key} "
                        f"issue={issue_id} missing={sorted(_snap_missing)}")
        except Exception as _e:
            if isinstance(_pim, dict):
                _pim["context_degraded"] = "org_snapshot"
            log.warning(
                f"org-context snapshot read degraded (issue 属 runtime 域，域读失败，"
                f".org-context/ 未注入) repo={repo_key} issue={issue_id} "
                f"route={_domain_route_label('runtime')} target_db=runtime "
                f"pid={os.getpid()} host={_host_label()}: {_e}")

    return {"project_info": _pif, "meta": _pim, "knowledge": _know}


def _obs_gate_failure_reason(skill: str, sid: int, kind: str,
                             detail: dict | None) -> str:
    d = detail or {}
    status = d.get("status", "")
    code = d.get("errorCode", "") or "-"
    rid = d.get("requestId", "") or "-"
    marker = {"denied": "obs_denied", "upstream": "obs_upstream"}.get(kind, "obs_error")
    return (f"skill '{skill}' (sid={sid}) materialization source unavailable: "
            f"OBS access failed (non-missing, {marker} op=get "
            f"status={status or 0} errorCode={code} requestId={rid}); "
            f"retry later and check AK/SK, bucket policy and host clock skew")


def verify_skill_materializable(skill: str, skill_id: int = 0, repo_key: str = "",
                                user_id: str | int = "",
                                allow_user: bool = True) -> tuple:
    skill = (skill or "").strip()
    if not skill:
        return True, "skill not configured", 0
    from src.domains.mgmt.public import (
        resolve_skill_id, get_skill_by_id, get_skill_path, get_skill_object_key,
    )
    sid = int(skill_id or 0)
    if not sid:
        try:
            sid = int(resolve_skill_id(skill, repo_key=repo_key, user_id=user_id,
                                       allow_user=allow_user) or 0)
        except Exception:
            sid = 0
    if sid:
        _sk = None
        try:
            _sk = get_skill_by_id(sid)
        except Exception:
            _sk = None
        if not _sk:
            return False, f"skill '{skill}' (sid={sid}) not found or inactive", sid
        _okey = (_sk.get("file_path") or "").strip() or get_skill_object_key(sid)
        _storage_unavailable = False
        _obs_kind = ""
        _obs_detail: dict | None = None
        if _okey:
            _st = None
            try:
                from src.domains.runtime.storage import get_skill_storage
                _st = get_skill_storage()
            except Exception:
                _st = None
            if _st is not None:
                try:
                    _read_object = getattr(_st, "read_object", None)
                    if callable(_read_object):
                        _data, _obs_kind, _obs_detail = _read_object(_okey)
                    elif _st.read_bytes(_okey) is not None:
                        _obs_kind = "ok"
                    else:
                        _obs_kind = "missing"
                except Exception as _re:
                    _obs_kind = "upstream"
                    _obs_detail = {"kind": "upstream", "status": 0, "message": str(_re)}
                if _obs_kind == "ok":
                    return True, f"obs object ok (key={_okey})", sid
            else:
                _storage_unavailable = True
        try:
            _full = get_skill_path(sid)
        except Exception:
            _full = ""
        if _full:
            from src.domains.runtime.engine.skill_materialize import validate_skill_dir
            ok, missing, _extra, _vd = validate_skill_dir(os.path.dirname(_full))
            if ok:
                return True, "local skill dir ok", sid
            if _obs_kind and _obs_kind not in ("ok", "missing"):
                _reason = _obs_gate_failure_reason(skill, sid, _obs_kind, _obs_detail)
                log.warning(f"skill gate: {_reason}")
                return False, _reason, sid
            _st_note = "storage unavailable; " if _storage_unavailable else ""
            return False, (f"skill '{skill}' (sid={sid}) materialization source missing: "
                           f"{_st_note}no readable obs object"
                           + (f" (key={_okey})" if _okey else " (file_path empty)")
                           + f", local dir incomplete (missing: {', '.join(missing[:5])}); "
                           f"re-upload the skill package to fix"), sid
        if _obs_kind and _obs_kind not in ("ok", "missing"):
            _reason = _obs_gate_failure_reason(skill, sid, _obs_kind, _obs_detail)
            log.warning(f"skill gate: {_reason}")
            return False, _reason, sid
        _st_note = "storage unavailable; " if _storage_unavailable else ""
        return False, (f"skill '{skill}' (sid={sid}) materialization source missing: "
                       f"{_st_note}no obs file_path and no local skill dir; "
                       f"re-upload the skill package to fix"), sid
    try:
        from src.kernel.config import resolve_official_skill_path
        _official = resolve_official_skill_path(skill)
        if _official and os.path.isfile(_official):
            return True, "official skill bundle ok", 0
    except Exception:
        pass
    return False, (f"skill '{skill}' unresolvable (no skill row, no official bundle); "
                   f"check scene skill binding or upload the skill first"), 0


TASK_CLAIMABLE_STATUSES = ("queued", "pending", "running")


def is_task_claimable(status) -> bool:
    return (status or "") in TASK_CLAIMABLE_STATUSES


REPO_DISPATCH_BUSY = "REPO_DISPATCH_BUSY"
_REPO_DISPATCH_LEASE_TTL = 30
_REPO_DISPATCH_LEASE_WAIT_SECONDS = _REPO_DISPATCH_LEASE_TTL + 5
_REPO_DISPATCH_LEASE_JITTER_RATIO = 0.2
_REPO_DISPATCH_LEASE_RETRY_INTERVAL = 0.25


REPO_DISPATCH_BUSY_LOG_FINGERPRINT = "task enqueue busy for repo"


class RepoDispatchBusyError(RuntimeError):

    error_code = REPO_DISPATCH_BUSY

    def __init__(self, repo_key: str, waited_seconds: float = 0.0):
        self.repo_key = repo_key or ""
        self.waited_seconds = float(waited_seconds or 0.0)
        super().__init__(f"{REPO_DISPATCH_BUSY_LOG_FINGERPRINT} {repo_key}")


def acquire_repo_dispatch_lease(repo_key: str) -> tuple[str, float]:
    dispatch_lease_key = repo_dispatch_lease_key(repo_key) if repo_key else ""
    if not dispatch_lease_key:
        return "", 0.0
    _lease_t0 = time.monotonic()
    _lease_ok = acquire_lock_with_retry(
        dispatch_lease_key, ttl=_REPO_DISPATCH_LEASE_TTL,
        interval=_REPO_DISPATCH_LEASE_RETRY_INTERVAL,
        wait_seconds=_REPO_DISPATCH_LEASE_WAIT_SECONDS,
        jitter_ratio=_REPO_DISPATCH_LEASE_JITTER_RATIO)
    _lease_waited = time.monotonic() - _lease_t0
    try:
        from src.domains.insight.public import (
            record_repo_dispatch_busy, record_repo_dispatch_lease_wait)
        record_repo_dispatch_lease_wait(repo_key, _lease_waited)
        if not _lease_ok:
            record_repo_dispatch_busy(repo_key)
    except Exception as _obs_e:
        log.debug(f"repo dispatch lease metrics skipped: {_obs_e}")
    if not _lease_ok:
        raise RepoDispatchBusyError(repo_key, waited_seconds=_lease_waited)
    return dispatch_lease_key, _lease_waited


def _collect_dispatch_attachments(repo_key: str, issue_id: str, agent_type: str) -> list:
    from src.domains.runtime.issues_center import collect_task_attachments
    return collect_task_attachments(repo_key, issue_id, agent_type)


def event_seq_owned_by_other_task(cursor, event_seq, *, repo_key="", issue_id="",
                                  agent_type="", exclude_task_id=""):
    if not event_seq:
        return None
    try:
        cursor.execute(
            "SELECT id, repo_key, issue_id, agent_type FROM agent_tasks "
            "WHERE event_seq=? ORDER BY created_at ASC, id ASC",
            (event_seq,))
        rows = cursor.fetchall() or []
    except Exception as e:
        log.warning(f"event_seq ownership probe failed seq={event_seq}: {e}")
        return None
    if not rows:
        return None
    _repo = (repo_key or "").strip()
    _issue = (issue_id or "").strip()
    _agent = (agent_type or "").strip()

    def _conflict(_rk, _ii, _at):
        if _repo and _rk and _repo != _rk:
            return True
        if _agent and _at and _agent != _at:
            return True
        return bool(_issue and _ii and _issue != _ii)

    _owner_id, _owner_rk, _owner_ii, _owner_at = rows[0]
    _owner = {
        "task_id": str(_owner_id or ""),
        "repo_key": str(_owner_rk or "").strip(),
        "issue_id": str(_owner_ii or "").strip(),
        "agent_type": str(_owner_at or "").strip(),
    }
    if not _conflict(_owner["repo_key"], _owner["issue_id"], _owner["agent_type"]):
        return None
    return _owner


def _enqueue_target_is_sandbox(runtime_id, pool_engine_ids: str = "") -> bool:
    _ids = []
    try:
        _rid = int(runtime_id or 0)
        if _rid > 0:
            _ids.append(_rid)
    except (TypeError, ValueError):
        pass
    if not _ids and pool_engine_ids:
        try:
            _ids = [int(x) for x in json.loads(pool_engine_ids) if int(x) > 0]
        except Exception:
            _ids = []
    if not _ids:
        return False
    from src.domains.runtime.engine.provider_check import MANAGED_RUNTIME_TYPES
    try:
        with db_lock:
            c = _rt_db.cursor()
            _ph = ",".join("?" for _ in _ids)
            _rows = c.execute(
                f"SELECT COALESCE(runtime_type,'') FROM agent_runtimes WHERE id IN ({_ph})",
                _ids).fetchall()
        return any(str(r[0] or "").strip().lower() in MANAGED_RUNTIME_TYPES
                   for r in _rows)
    except Exception as e:
        log.warning(f"enqueue: sandbox runtime probe failed runtime_id={runtime_id}: {e}")
        return False


class TaskEnvInjectBlocked(RuntimeError):
    pass


ENQUEUE_PARAM_INVALID = "ENQUEUE_PARAM_INVALID"
DISPATCH_ROUTE_MISSING = "DISPATCH_ROUTE_MISSING"


class EnqueueParamError(ValueError):
    """入队参数校验的结构化错误（Issue #7747）。

    保留 ValueError 基类兼容既有调用方 ``except ValueError``；携带稳定 error_code
    与 retryable，事件管道据此按具体错误码收口。
    """

    error_code = ENQUEUE_PARAM_INVALID
    retryable = False

    def __init__(self, message, *, error_code=None, retryable=False, **detail):
        if error_code:
            self.error_code = error_code
        self.retryable = bool(retryable)
        self.detail = dict(detail)
        for key, value in self.detail.items():
            setattr(self, key, value)
        super().__init__(message)


class DispatchRouteError(EnqueueParamError):
    """派发路由缺失引发的结构化 dispatching 错误（Issue #7747）。"""

    error_code = DISPATCH_ROUTE_MISSING


def _positive_pool_engine_ids(value) -> list:
    """解析 pool_engine_ids JSON 列表，仅保留正整数引擎 id（保持顺序）。"""
    if not isinstance(value, str) or not value.strip():
        return []
    try:
        parsed = json.loads(value)
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    ids = []
    for item in parsed:
        try:
            rid = int(item)
        except (TypeError, ValueError):
            continue
        if rid > 0 and rid not in ids:
            ids.append(rid)
    return ids


@dataclass
class DispatchRouteContext:
    """派发路由校验入参集合。"""

    runtime_id: object
    pool_agent_type: str = ""
    agent_type: str = ""
    repo_key: str = ""
    issue_id: str = ""
    scene_id: str = ""
    user_id: int = 0
    pool_engine_ids: str = ""
    pool_engine_source: str = ""
    env: dict = None


def _positive_runtime_id(runtime_id) -> int:
    """校验显式 runtime_id：0/空表示未指定，其余必须为正整数。"""
    if runtime_id is None:
        return 0
    if isinstance(runtime_id, bool):
        raise EnqueueParamError("runtime_id must be a positive integer",
                                error_code=ENQUEUE_PARAM_INVALID,
                                runtime_id=runtime_id)
    if isinstance(runtime_id, str):
        raw = runtime_id.strip()
        if not raw or raw == "0":
            return 0
        if not raw.lstrip("+-").isdigit():
            raise EnqueueParamError("runtime_id must be a positive integer",
                                    error_code=ENQUEUE_PARAM_INVALID,
                                    runtime_id=runtime_id)
        rid = int(raw)
    elif isinstance(runtime_id, int):
        rid = runtime_id
    else:
        raise EnqueueParamError("runtime_id must be a positive integer",
                                error_code=ENQUEUE_PARAM_INVALID,
                                runtime_id=runtime_id)
    if rid < 0:
        raise EnqueueParamError("runtime_id must be a positive integer",
                                error_code=ENQUEUE_PARAM_INVALID,
                                runtime_id=runtime_id)
    return rid


def ensure_dispatch_route(ctx: DispatchRouteContext):
    """校验派发路由参数；缺参时回退场景绑定引擎池（Issue #7747）。

    返回 ``(runtime_id, pool_agent_type, pool_engine_ids, pool_engine_source)``。
    显式正整数 runtime_id 或非空 pool_agent_type 原样放行；两者都缺失时，仅在
    agent_type 非空时回退场景绑定引擎池，池 id 经正整数过滤后回写；agent_type
    为空或池不可用则抛 DispatchRouteError（结构化 error_code）。
    """
    from src.domains.runtime.engine.engine_select import (
        POOL_SOURCE_SCENE, get_scene_pool_engine_ids)
    _rid = _positive_runtime_id(ctx.runtime_id)
    _pool_type = str(ctx.pool_agent_type or "").strip()
    _agent_type = str(ctx.agent_type or "").strip()
    if _rid or _pool_type:
        return _rid, _pool_type, ctx.pool_engine_ids, ctx.pool_engine_source
    _ids = _positive_pool_engine_ids(ctx.pool_engine_ids)
    _scene = str(ctx.scene_id or (ctx.env or {}).get("GRAPE_SCENE_ID") or "").strip()
    if not _ids and not _scene and ctx.repo_key:
        try:
            from src.api.session_store import resolve_scene_id as _rsid
            _scene = str(_rsid(ctx.repo_key, ctx.issue_id or "") or "").strip()
        except Exception as _rs_e:
            log.warning(f"ensure_dispatch_route: resolve scene failed repo={ctx.repo_key}: {_rs_e}")
    if not _ids and _scene and _agent_type:
        try:
            _pool = get_scene_pool_engine_ids(
                _scene, _agent_type, repo_key=ctx.repo_key or "", user_id=ctx.user_id or 0)
            _ids = _positive_pool_engine_ids(_pool)
        except Exception as _pool_e:
            log.warning(f"ensure_dispatch_route: scene pool fallback failed "
                        f"scene={_scene} agent={_agent_type}: {_pool_e}")
    if _ids and _agent_type:
        return (0, _agent_type, json.dumps(_ids),
                ctx.pool_engine_source or POOL_SOURCE_SCENE)
    raise DispatchRouteError(
        "runtime_id or pool_agent_type is required (确定路由 D3)",
        runtime_id=_rid,
        pool_agent_type=_pool_type,
        agent_type=_agent_type,
        repo_key=ctx.repo_key or "",
        scene_id=_scene,
        retryable=False)


def enqueue_task(*, agent_session_id, runtime_id, prompt, cwd="",
                 runtime_session_id="", event_type="", account="", user_id=0,
                 repo_gitcode_token="", user_gitcode_token="", env_extra=None,
                 event_seq=None, issue_id="", repo_key="", agent_type="",
                 skill="", skill_path="", skill_id=0, server_url="", issue_session_id="",
                 project_info_files=None, project_info_meta=None, knowledge_files=None,
                 project_info_file_urls=None, knowledge_file_urls=None,
                 attachments=None,
                 pool_agent_type="", affinity_runtime_id=0, pool_tag="", pool_engine_ids="",
                 pool_engine_source="", pool_selector="", engine_priorities="",
                 pool_explicit=None, allow_user=True):
    if not agent_session_id:
        raise EnqueueParamError("agent_session_id is required",
                                error_code=ENQUEUE_PARAM_INVALID)
    runtime_id, pool_agent_type, pool_engine_ids, pool_engine_source = \
        ensure_dispatch_route(DispatchRouteContext(
            runtime_id=runtime_id, pool_agent_type=pool_agent_type,
            agent_type=agent_type, repo_key=repo_key, issue_id=issue_id,
            user_id=user_id, pool_engine_ids=pool_engine_ids,
            pool_engine_source=pool_engine_source, env=env_extra))
    # / 回归复核：入队前置空候选校验——pool_engine_ids 为 JSON 空数组 "[]" 时：
    # '[]' 是 truthy 字符串但没有任何引擎能通过 claim 守卫，任务会卡死无人认领。
    # 任何来源（含 auto）空名单一律拒绝入队（宁失败不跑飞， 硬约束）：
    # 绑定全空说明绑定本身失效，不降级为 "" 全量广播，交由人工改绑/扩池。
    _pei_653 = None
    if pool_engine_ids:
        try:
            _pei_653 = json.loads(pool_engine_ids)
        except Exception:
            _pei_653 = None
        if isinstance(_pei_653, list) and not _pei_653:
            raise EnqueueParamError(
                "pool_engine_ids resolved to an empty engine list (source="
                f"{pool_engine_source or 'scene'}, agent={pool_agent_type}); refusing enqueue "
                "to avoid silent global-pool fallback (Issue #653/#6990)",
                error_code=ENQUEUE_PARAM_INVALID)
    # 显式引擎集合标记——仅记录 pool_engine_ids 的来源（用户显式圈定 vs
    # 无约束广播/自动选择）；认领侧不据此放行，集合非空即为判据（见 ）。调用方未
    # 显式传时按来源推导（scene/directed → 1；auto/空池 → 0），推导单点在
    # engine_select.resolve_pool_explicit，避免各入队入口各写一套。
    try:
        from src.domains.runtime.engine.engine_select import resolve_pool_explicit as _rpe_5978
        pool_explicit = _rpe_5978(pool_engine_ids, pool_engine_source, hint=pool_explicit)
    except Exception as _rpe_e:
        log.warning(f"enqueue_task: resolve pool_explicit failed, default 0: {_rpe_e}")
        pool_explicit = 0
    _orig_event_seq = None
    _seq_domain_mismatch = ""
    if event_seq not in (None, "") and str(event_type or "") != "autopilot_event":
        try:
            if _enqueue_target_is_sandbox(runtime_id, pool_engine_ids):
                from src.domains.runtime.event_store import normalize_task_event_seq
                event_seq, _orig_event_seq, _seq_domain_mismatch = \
                    normalize_task_event_seq(repo_key, event_seq)
                if _seq_domain_mismatch:
                    log.warning(
                        f"enqueue: non-live event_seq rejected task_seq={_orig_event_seq} "
                        f"repo={repo_key or '-'} agent={agent_type or '-'} "
                        f"reason={_seq_domain_mismatch}")
        except Exception as _seq_e:
            log.warning(f"enqueue: event_seq domain check failed repo={repo_key}: {_seq_e}")
    from src.domains.runtime.engine.run_identity import new_unique_task_id
    task_id = new_unique_task_id()
    if not (event_type or "").strip() and event_seq:
        from src.domains.runtime.event_store import resolve_event_type_for_seq
        event_type, _event_type_hit = resolve_event_type_for_seq(
            event_seq, context=f"enqueue_task task={task_id}: event_type backfill")
        if _event_type_hit:
            log.info(f"enqueue_task: event_type backfilled from events "
                     f"seq={event_seq} -> {event_type} (task {task_id})")
    if (pool_selector or "").strip() and (pool_engine_ids or "").strip() not in ("", "[]"):
        log.warning(f"enqueue_task: conflicting pool_engine_ids={pool_engine_ids} and "
                    f"pool_selector={pool_selector} (task {task_id}); id pool wins, "
                    f"dropping stale selector (three-column exclusivity)")
        pool_selector = ""
    skill_files = {}
    _skill_obs_key = ""
    _resolved_skill_id = 0
    _skill_file_name = skill or ""
    if skill:
        try:
            from src.domains.mgmt.public import resolve_skill_id, get_skill_path, get_skill_object_key, get_skill_by_id
            if skill_id:
                _sk = get_skill_by_id(skill_id)
                if _sk:
                    _sid = skill_id
                    _path = get_skill_path(skill_id)
                    _okey = _sk.get("file_path") or ""
                else:
                    _sid = (resolve_skill_id(skill, repo_key=repo_key, user_id=user_id,
                                             allow_user=allow_user)
                            or resolve_skill_id(skill, allow_user=allow_user))
                    _path = get_skill_path(_sid) if _sid else (skill_path or "")
                    _okey = get_skill_object_key(_sid) if _sid else ""
            else:
                _sid = (resolve_skill_id(skill, repo_key=repo_key, user_id=user_id,
                                         allow_user=allow_user)
                        or resolve_skill_id(skill, allow_user=allow_user))
                _path = get_skill_path(_sid) if _sid else (skill_path or "")
                _okey = get_skill_object_key(_sid) if _sid else ""
            _resolved_skill_id = int(_sid or 0)
            _rrow = (_sk if (skill_id and _sk) else
                     (get_skill_by_id(_resolved_skill_id) if _resolved_skill_id else None))
            _skill_file_name = (_rrow.get("skill_name") if _rrow else "") or skill
            if _path and os.path.isdir(os.path.dirname(_path)) and not _okey:
                skill_files = _pack_skill_dir(_skill_file_name, _path)
            if _okey and not skill_files:
                _skill_obs_key = _okey
                skill_files = {_skill_file_name: {"__obs_key__": _okey}}
        except Exception as e:
            log.warning(f"enqueue: skill pack failed for {skill}: {e}")
    _collected = None
    if project_info_files is None or knowledge_files is None:
        try:
            _collected = collect_knowledge_files(repo_key, agent_type=agent_type, issue_id=issue_id)
            if project_info_files is None:
                project_info_files = {rel: v["content"] for rel, v in _collected["project_info"].items()}
                project_info_meta = _collected["meta"]
            if knowledge_files is None:
                knowledge_files = {rel: v["content"] for rel, v in _collected["knowledge"].items()}
        except Exception as e:
            log.warning(f"enqueue: collect_knowledge_files failed for {repo_key}: {e}")
            if project_info_files is None:
                project_info_files = {}
                project_info_meta = {}
            if knowledge_files is None:
                knowledge_files = {}
            _collected = {"project_info": {}, "knowledge": {}}
    try:
        from src.domains.runtime.storage import get_storage
        _storage = get_storage()
    except Exception:
        _storage = None
    if _storage:
        if _collected is None:
            try:
                _collected = collect_knowledge_files(repo_key, agent_type=agent_type, issue_id=issue_id)
            except Exception:
                _collected = {"project_info": {}, "knowledge": {}}
        _all_filtered = {}
        _all_filtered.update(_collected.get("project_info") or {})
        _all_filtered.update(_collected.get("knowledge") or {})
        _file_urls = _storage.generate_file_urls(_all_filtered) if _all_filtered else {}
    else:
        _file_urls = {}
    project_info_file_urls = {k: v for k, v in _file_urls.items()
                              if k.startswith("member/") or k in _PROJECT_INFO_FILES}
    knowledge_file_urls = {k: v for k, v in _file_urls.items()
                           if not k.startswith("member/") and k not in _PROJECT_INFO_FILES}
    if project_info_file_urls:
        project_info_files = {k: ("" if k in project_info_file_urls else v)
                              for k, v in (project_info_files or {}).items()}
    if knowledge_file_urls:
        knowledge_files = {k: ("" if k in knowledge_file_urls else v)
                           for k, v in (knowledge_files or {}).items()}
    if attachments is None:
        attachments = _collect_dispatch_attachments(repo_key, issue_id, agent_type)
    if not isinstance(attachments, list):
        attachments = []
    env = dict(env_extra or {})
    env["GRAPE_TASK_ID"] = task_id
    for k, v in _collect_server_env(user_id, account, agent_type=agent_type).items():
        env.setdefault(k, v)
    if "GRAPE_SERVER_URL" not in env:
        from src.kernel.prompt_builder import resolve_task_server_env as _resolve_6810
        for _k, _v in _resolve_6810(runtime_id).items():
            env.setdefault(_k, _v)
    from src.domains.runtime.pipeline.event_pipeline import (
        block_task_env_inject_failure as _gate_6810,
    )
    if _gate_6810(event_seq, repo_key, env, where="enqueue"):
        raise TaskEnvInjectBlocked(
            "GRAPE_SERVER_URL missing before dispatch; task not created (Issue #6810)")
    try:
        from src.domains.runtime.engine.session_tmpdir import inject_session_tmpdir_env
        inject_session_tmpdir_env(env, task_id)
    except Exception as _tmp_e:
        log.warning(f"enqueue: inject session tmpdir failed for {task_id}: {_tmp_e}")
    for k, v in _runtime_timeout_env_kv().items():
        env.setdefault(k, v)
    env["GRAPE_BOUND_SKILL"] = (skill or "").strip()
    _tk_uid = user_id or 0
    _usr = env.get("USER_ID") or ""
    if str(_usr).isdigit():
        _tk_uid = int(str(_usr))
    _token_diag = issue_and_inject_session_token(
        env, session_key=task_id, repo_key=repo_key, agent_type=agent_type,
        user_id=_tk_uid, task_id="", scope="enqueue")
    _sandbox_server_hint = ""
    try:
        from src.domains.mgmt.public import get_server_base_url as _gsbu
        _sandbox_server_hint = (_gsbu() or "").strip().rstrip("/")
    except Exception:
        pass
    _server_url = server_url or ""
    if not _server_url:
        try:
            from src.domains.mgmt.public import get_worker_connect_url
            _server_url = get_worker_connect_url()
        except Exception:
            pass
    if not engine_priorities and pool_engine_ids and agent_type:
        try:
            _prio_scene = env.get("GRAPE_SCENE_ID") or ""
            if _prio_scene:
                from src.domains.runtime.engine.engine_select import get_scene_engine_priorities
                engine_priorities = get_scene_engine_priorities(
                    _prio_scene, agent_type, repo_key=repo_key, user_id=user_id)
        except Exception as _prio_e:
            log.warning(f"enqueue: resolve engine priorities failed for {repo_key}/{agent_type}: {_prio_e}")
    _task_span = None
    _task_trace_context = ""
    try:
        from src.kernel.otel import start_task_span, snapshot_trace_context
        _pipeline_tid = ""
        if repo_key and issue_id:
            try:
                from src.domains.insight.public import pipeline_trace_id
                _pipeline_tid = pipeline_trace_id(repo_key, issue_id, task_id)
            except Exception:
                pass
        _task_span, _ = start_task_span(f"task {task_id} {agent_type or 'task'} enqueue", {
            "task_id": task_id, "agent_type": agent_type, "skill": skill,
            "repo_key": repo_key, "issue_id": issue_id, "runtime_id": runtime_id,
            "pool_tag": pool_tag, "pipeline_trace_id": _pipeline_tid,
            "event_seq": event_seq, "event_type": event_type,
        })
        if _task_span is not None:
            _task_trace_context = snapshot_trace_context(_task_span)
    except Exception:
        _task_span = None
        _task_trace_context = ""
    try:
        from src.domains.mgmt.public import engine_ref_snapshot
        _snap = engine_ref_snapshot(runtime_id, pool_engine_ids or "")
        from src.kernel.otel import start_task_span, snapshot_trace_context
        _pipeline_tid = ""
        if repo_key and issue_id:
            try:
                from src.domains.insight.public import pipeline_trace_id
                _pipeline_tid = pipeline_trace_id(repo_key, issue_id, task_id)
            except Exception:
                pass
        _task_span, _ = start_task_span(f"task {task_id} {agent_type or 'task'} enqueue", {
            "task_id": task_id, "agent_type": agent_type, "skill": skill,
            "repo_key": repo_key, "issue_id": issue_id, "runtime_id": runtime_id,
            "pool_tag": pool_tag, "pipeline_trace_id": _pipeline_tid,
            "event_seq": event_seq, "event_type": event_type,
        })
        if _task_span is not None:
            _task_trace_context = snapshot_trace_context(_task_span)
    except Exception:
        _snap = (None, "", "")
    dispatch_lease_key, _ = acquire_repo_dispatch_lease(repo_key)
    try:
        with db_lock:
            c = _rt_db.cursor()
            _avail = _table_columns("agent_tasks")
            _insert_cols = [x for x in _TASK_COLUMNS_LIST if x not in _TASK_SIGNAL_COLUMNS and x in _avail]
            _unmapped_event = None
            _unmapped_event_seq = event_seq
            if event_seq:
                _unmapped_event = event_seq_owned_by_other_task(
                    c, event_seq, repo_key=repo_key, issue_id=issue_id,
                    agent_type=agent_type)
                if _unmapped_event:
                    log.warning(
                        "enqueue_task: event_seq unmapped (seq owned by another task) "
                        f"task_id={task_id} event_seq={event_seq} "
                        f"occupied_task_id={_unmapped_event.get('task_id') or '-'} "
                        f"occupied_repo_key={_unmapped_event.get('repo_key') or '-'} "
                        f"occupied_issue_id={_unmapped_event.get('issue_id') or '-'} "
                        f"occupied_agent_type={_unmapped_event.get('agent_type') or '-'} "
                        f"task_repo_key={repo_key or '-'} task_issue_id={issue_id or '-'} "
                        f"task_agent_type={agent_type or '-'}; cleared event_seq, "
                        "set event_seq_unmapped=1 (Issue #6573)")
                    event_seq = None
            _insert_vals = {
                "id": task_id,
                "agent_session_id": agent_session_id,
                "runtime_id": runtime_id,
                "event_seq": event_seq,
                "event_seq_unmapped": 1 if _unmapped_event else 0,
                "sandbox_local_seq": _orig_event_seq,
                "seq_domain_mismatch": _seq_domain_mismatch or "",
                "issue_id": issue_id or "", "repo_key": repo_key or "",
                "agent_type": agent_type or "", "skill": _skill_file_name or skill or "",
                "skill_id": _resolved_skill_id or (skill_id or 0),
                "skill_allow_user": 1 if allow_user else 0,
                "prompt": prompt, "cwd": cwd or "", "runtime_session_id": runtime_session_id or "",
                "event_type": event_type or "", "account": account or "", "user_id": user_id or 0,
                "repo_gitcode_token": repo_gitcode_token or "", "user_gitcode_token": user_gitcode_token or "",
                "env_extra": _encrypt_env_extra_for_write(env), "skill_files": json.dumps(skill_files), "server_url": _server_url,
                "sandbox_server_url": _sandbox_server_hint,
                "issue_session_id": issue_session_id or "",
                "project_info_files": json.dumps(project_info_files), "project_info_meta": json.dumps(project_info_meta),
                "knowledge_files": json.dumps(knowledge_files),
                "project_info_file_urls": json.dumps(project_info_file_urls), "knowledge_file_urls": json.dumps(knowledge_file_urls),
                "attachments": json.dumps(attachments, ensure_ascii=False),
                "attempts": 0, "pool_agent_type": pool_agent_type or "", "affinity_runtime_id": affinity_runtime_id or 0,
                "pool_tag": pool_tag or "", "pool_engine_ids": pool_engine_ids or "",
                "pool_engine_uids": _snap[2], "engine_uid": _snap[0], "engine_name_snapshot": _snap[1],
                "pool_selector": pool_selector or "",
                "pool_engine_source": pool_engine_source or "",
                "pool_explicit": int(pool_explicit or 0),
                "engine_priorities": engine_priorities or "",
                "status": "queued", "exit_code": None, "result_text": "",
                "errors": (json.dumps(
                    ([_token_diag] if _token_diag else [])
                    + ([{"code": "EVENT_SEQ_UNMAPPED",
                         "event_seq": _unmapped_event_seq,
                         "occupied_task_id": _unmapped_event.get("task_id") or ""}]
                       if _unmapped_event else []),
                    ensure_ascii=False)
                    if (_token_diag or _unmapped_event) else ""),
                "stderr": "",
                "usage_json": "{}", "started_at": None, "completed_at": None,
                "pending_since": None,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            try:
                if "trace_context" in _insert_cols and "trace_context" not in _insert_vals:
                    _insert_vals["trace_context"] = _task_trace_context
            except Exception:
                pass
            _reuse_placeholder_id = ""
            try:
                from src.domains.runtime.engine.takeover_window import (
                    PLACEHOLDER_EVENT_TYPE as _PH_EVENT_TYPE,
                    PLACEHOLDER_OCCUPYING_STATUSES as _PH_OCCUPYING,
                )
                if event_type == _PH_EVENT_TYPE:
                    _ph_status_sql = ",".join("?" * len(_PH_OCCUPYING))
                    _ph_row = c.execute(
                        "SELECT id FROM agent_tasks WHERE repo_key=? AND event_seq=? "
                        "AND agent_type=? AND event_type=? "
                        f"AND status IN ({_ph_status_sql}) "
                        "ORDER BY created_at ASC, id ASC LIMIT 1",
                        (repo_key or "", event_seq, agent_type or "",
                         _PH_EVENT_TYPE, *_PH_OCCUPYING)).fetchone()
                    _reuse_placeholder_id = str(_ph_row[0] or "") if _ph_row else ""
            except Exception as _phe:
                log.warning(f"enqueue_task: placeholder dedupe check failed: {_phe}")
            if _reuse_placeholder_id:
                task_id = _reuse_placeholder_id
                log.info(f"enqueue_task: reuse unfinished placeholder task={task_id} "
                         f"seq={event_seq} agent={agent_type}")
            else:
                c.execute(
                    f"INSERT INTO agent_tasks ({', '.join(_insert_cols)}) VALUES ({','.join(['?'] * len(_insert_cols))})",
                    [_insert_vals[x] for x in _insert_cols],
                )
                _rt_db.commit()
                try:
                    from src.domains.runtime.engine import queue_starve as _qs
                    _explicit_gate_applied = False
                    _explicit_probe_failed = False
                    _route_tag = (pool_tag or pool_agent_type or "").strip()
                    from src.domains.runtime.engine.takeover_window import (
                        normalize_engine_ids as _normalize_engine_ids,
                    )
                    _explicit_ids = _normalize_engine_ids(_pei_653)
                    if _explicit_ids and int(runtime_id or 0) == 0:
                        _gate_result = _enqueue_explicit_pool_reachability_gate(
                            c, task_id=task_id, engine_ids=_explicit_ids,
                            pool_tag=_route_tag, repo_key=repo_key or "",
                            task_user_id=user_id or 0)
                        _explicit_gate_applied = (_gate_result == "converged")
                        _explicit_probe_failed = (_gate_result == "fail_open")
                    if (not _explicit_gate_applied and not _explicit_probe_failed
                            and _qs.should_gate(
                                runtime_id=runtime_id, pool_tag=pool_tag,
                                pool_agent_type=pool_agent_type)):
                        _probe = _qs.probe_claim_candidates(
                            c, pool_tag=pool_tag or pool_agent_type,
                            repo_key=repo_key or "", user_id=user_id or 0,
                            engine_ids=_explicit_ids or None)
                        _qs.apply_structural_gate(
                            c, task_id=task_id, probe=_probe, commit=_rt_db.commit)
                except Exception as _qs_e:
                    log.warning(
                        "enqueue: queue-starved gate skipped "
                        f"task={task_id} repo_key={repo_key or '-'} "
                        f"pool_tag={(pool_tag or pool_agent_type) or '-'} "
                        f"error_type={type(_qs_e).__name__} error={_qs_e}")
    finally:
        if dispatch_lease_key:
            release_lock(dispatch_lease_key)
    from src.domains.runtime.engine.instances import runtime_instance_name
    _inst = runtime_instance_name(runtime_id)
    log.info(f"Task enqueued: {task_id} agent={agent_type} repo={repo_key} issue={issue_id or '-'} skill={skill} runtime={runtime_id}({_inst}) session={agent_session_id}")
    if _task_span is not None:
        try:
            _task_span.end()
        except Exception:
            pass
    try:
        from src.domains.insight.public import record_task_enqueued
        record_task_enqueued(task_id, event_type or agent_type or "other", runtime_id)
    except Exception:
        pass
    try:
        from src.domains.insight import public as _obs_public
        _obs_public.emit_event("task:enqueued", task_id=task_id,
                               payload={"agent_type": agent_type, "runtime_id": runtime_id,
                                        "repo_key": repo_key, "skill": skill})
    except Exception:
        pass
    return task_id


def set_agent_pool(agent_type: str, runtime_ids: list[int], weight: int = 1, priority: int = 5):
    if not agent_type:
        raise ValueError("agent_type is required")
    from src.domains.runtime.engine.broadcast_policy import (
        broadcast_member_admissible, is_missing_broadcast_column_error,
    )
    ids = [int(rid) for rid in (runtime_ids or [])]
    with db_lock:
        c = _rt_db.cursor()
        rejected = []
        has_broadcast = True
        for rid in ids:
            try:
                if has_broadcast:
                    c.execute(
                        "SELECT name, broadcast_enabled FROM agent_runtimes WHERE id=?",
                        (rid,))
                    row = c.fetchone()
                    raw_broadcast = row[1] if row else True
                else:
                    c.execute("SELECT name FROM agent_runtimes WHERE id=?", (rid,))
                    row = c.fetchone()
                    raw_broadcast = True
            except Exception as e:
                if has_broadcast and is_missing_broadcast_column_error(e):
                    has_broadcast = False
                    log.warning("set_agent_pool: broadcast_enabled column unavailable, "
                                "fallback to legacy schema")
                    c.execute("SELECT name FROM agent_runtimes WHERE id=?", (rid,))
                    row = c.fetchone()
                    raw_broadcast = True
                else:
                    log.warning(f"set_agent_pool: broadcast check failed rid={rid}: {e}")
                    raise
            if not row:
                continue
            ok, reason = broadcast_member_admissible(
                runtime_id=rid, name=row[0] or "", broadcast_enabled=raw_broadcast)
            if not ok:
                rejected.append(reason)
        if rejected:
            raise ValueError("; ".join(rejected))
        c.execute("DELETE FROM agent_type_runtime_pool WHERE agent_type=?", (agent_type,))
        for rid in ids:
            c.execute(
                "INSERT OR IGNORE INTO agent_type_runtime_pool (agent_type, runtime_id, weight, priority) VALUES (?,?,?,?)",
                (agent_type, int(rid), int(weight), int(priority)))
        _rt_db.commit()
    log.info(f"Agent pool set: {agent_type} -> {ids} (weight={weight}, priority={priority})")


def get_agent_pool(agent_type: str) -> list[dict]:
    from src.domains.runtime.engine.broadcast_policy import (
        broadcast_enabled_value, broadcast_member_admissible,
        is_missing_broadcast_column_error,
    )
    with db_lock:
        c = _rt_db.cursor()
        try:
            c.execute(
                "SELECT p.runtime_id, p.weight, p.priority, p.enabled, p.remark, "
                "       r.name, r.status, r.healthy, r.busy_slots, r.max_concurrent, r.version, "
                "       r.credential_id, COALESCE(rc.device_name, ''), COALESCE(rc.last_ip, ''), "
                "       r.broadcast_enabled "
                "FROM agent_type_runtime_pool p "
                "LEFT JOIN agent_runtimes r ON r.id = p.runtime_id "
                "LEFT JOIN runtime_credentials rc ON rc.id = r.credential_id "
                "WHERE p.agent_type=? ORDER BY p.priority ASC, p.id ASC",
                (agent_type,))
            rows = c.fetchall()
            has_broadcast = True
        except Exception as e:
            if not is_missing_broadcast_column_error(e):
                log.warning(f"get_agent_pool failed: {e}")
                raise
            log.warning("get_agent_pool: broadcast_enabled column unavailable, "
                        "fallback to legacy schema")
            c.execute(
                "SELECT p.runtime_id, p.weight, p.priority, p.enabled, p.remark, "
                "       r.name, r.status, r.healthy, r.busy_slots, r.max_concurrent, r.version, "
                "       r.credential_id, COALESCE(rc.device_name, ''), COALESCE(rc.last_ip, '') "
                "FROM agent_type_runtime_pool p "
                "LEFT JOIN agent_runtimes r ON r.id = p.runtime_id "
                "LEFT JOIN runtime_credentials rc ON rc.id = r.credential_id "
                "WHERE p.agent_type=? ORDER BY p.priority ASC, p.id ASC",
                (agent_type,))
            rows = c.fetchall()
            has_broadcast = False
    out = []
    for r in rows:
        raw_broadcast = r[14] if has_broadcast and len(r) > 14 else True
        ok, reason = broadcast_member_admissible(
            runtime_id=r[0], name=r[5] or "", broadcast_enabled=raw_broadcast)
        out.append({
            "runtime_id": r[0], "weight": r[1], "priority": r[2], "enabled": bool(r[3]),
            "remark": r[4] or "", "name": r[5] or "", "status": r[6] or "offline",
            "healthy": bool(r[7]), "busy_slots": r[8] or 0, "max_concurrent": r[9] or 0,
            "version": r[10] or "", "credential_id": r[11] or 0,
            "device_name": r[12] or "", "last_ip": r[13] or "",
            "broadcast_enabled": broadcast_enabled_value(raw_broadcast),
            "broadcast_admissible": ok,
            "broadcast_disabled": not ok,
            "broadcast_disabled_reason": reason,
        })
    return out


def pool_runtime_ids(agent_type: str) -> list[int]:
    with db_lock:
        c = _rt_db.cursor()
        try:
            c.execute(
                "SELECT p.runtime_id FROM agent_type_runtime_pool p "
                "JOIN agent_runtimes r ON r.id = p.runtime_id "
                "WHERE p.agent_type=? AND p.enabled=1 AND r.status='online'",
                (agent_type,))
            return [r[0] for r in c.fetchall()]
        except Exception:
            return []


def _issue_num(issue_id) -> int:
    if not issue_id:
        return 0
    m = re.search(r"(\d+)", str(issue_id))
    return int(m.group(1)) if m else 0


def _runtime_broadcast_enabled(cursor, runtime_id) -> bool:
    from src.domains.runtime.engine.broadcast_policy import is_missing_broadcast_column_error
    try:
        cursor.execute(
            "SELECT broadcast_enabled FROM agent_runtimes WHERE id=?", (runtime_id,))
        row = cursor.fetchone()
    except Exception as e:
        if not is_missing_broadcast_column_error(e):
            log.warning(f"_runtime_broadcast_enabled: query failed runtime={runtime_id}: {e}")
            raise
        return True
    if not row:
        return True
    return _broadcast_enabled_value(row[0])


_ENV_VIS_FAIL_TTL_SEC = _env_int("GRAPE_ENV_VIS_FAIL_TTL_SECONDS", 24 * 3600)
_ENV_VIS_BLOCK_LOG_INTERVAL = _env_int("GRAPE_ENV_VIS_BLOCK_LOG_SECONDS", 600,
                                      why="被闸门拦下的 runtime 告警节流窗口")
_ENV_VIS_BLOCK_THROTTLE_MAX_ENTRIES = 2048
_ENV_VIS_BLOCK_THROTTLE_TTL_FACTOR = 10
_env_vis_block_log_at: dict = {}
_env_vis_columns_missing = False


def _env_visibility_allows(runtime_id, *, cursor=None, now: float | None = None,
                           bound: bool = False) -> bool:
    if not runtime_id or bound:
        return True
    if (os.environ.get("GRAPE_ENV_VIS_GATE") or "").strip().lower() == "off":
        return True
    global _env_vis_columns_missing
    if _env_vis_columns_missing:
        return True
    _sql = ("SELECT env_probe_verdict, env_probed_at, env_visibility "
            "FROM agent_runtimes WHERE id=?")
    try:
        if cursor is not None:
            row = cursor.execute(_sql, (int(runtime_id),)).fetchone()
        else:
            with db_lock:
                row = _rt_db.cursor().execute(_sql, (int(runtime_id),)).fetchone()
    except Exception as _ce:
        _msg = str(_ce).lower()
        if any(_k in _msg for _k in ("no such column", "unknown column", "does not exist")):
            _env_vis_columns_missing = True
            log.warning(f"env visibility gate disabled (columns unavailable: {_ce})")
        else:
            log.debug(f"env visibility gate skipped on transient error: {_ce}")
        return True
    if not row:
        return True
    verdict = str(row[0] or "").strip().lower()
    if verdict != "fail":
        return True
    probed_at = str(row[1] or "").strip()
    try:
        from datetime import datetime as _dt
        ts = _dt.fromisoformat(probed_at.replace("Z", "+00:00")).timestamp()
    except Exception:
        return True
    if (now if now is not None else time.time()) - ts > _ENV_VIS_FAIL_TTL_SEC:
        return True

    _now = now if now is not None else time.time()
    _last = _env_vis_block_log_at.get(int(runtime_id), 0.0)
    if _now - _last >= _ENV_VIS_BLOCK_LOG_INTERVAL:
        _env_vis_block_log_at[int(runtime_id)] = _now
        if len(_env_vis_block_log_at) > _ENV_VIS_BLOCK_THROTTLE_MAX_ENTRIES:
            _cut = _now - _ENV_VIS_BLOCK_LOG_INTERVAL * _ENV_VIS_BLOCK_THROTTLE_TTL_FACTOR
            for _rk, _ts in list(_env_vis_block_log_at.items()):
                if _ts < _cut:
                    del _env_vis_block_log_at[_rk]
        log.warning(f"claim: runtime {runtime_id} blocked by env visibility fail "
                    f"(probed_at={probed_at}, suppressed repeats for "
                    f"{int(_ENV_VIS_BLOCK_LOG_INTERVAL)}s)")
    try:
        from src.domains.insight.observability import record_env_visibility_block
        record_env_visibility_block("contract_fail")
    except Exception as _m:
        log.debug(f"env visibility metric skipped: {_m}")
    return False


def _backfill_claim_event_type(task: dict | None, source: str) -> dict | None:
    if not task or (task.get("event_type") or "").strip():
        return task
    seq = task.get("event_seq") or 0
    if not seq:
        return task
    from src.domains.runtime.event_store import resolve_event_type_for_seq
    _value, _hit = resolve_event_type_for_seq(
        seq, context=f"{source} task={task.get('id') or ''}: event_type backfill")
    if _hit:
        task["event_type"] = _value
        log.info(f"{source}: event_type backfilled from events seq={seq} -> {_value} "
                 f"(task {task.get('id') or ''}, was empty; dispatched to worker)")
    return task


def _recover_stale_dispatched() -> None:
    _STALE_RECOVER_MAX_ATTEMPTS = 50
    _stale = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
    _active_cutoff = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
    try:
        with _rt_read_ctx() as c:
            c.execute(
                "SELECT id, runtime_id, event_seq, attempts FROM agent_tasks "
                "WHERE status='dispatched' AND started_at < ? AND started_at IS NOT NULL",
                (_stale,))
            stale_rows = c.fetchall() or []
            if not stale_rows:
                return
            _ids = [r[0] for r in stale_rows]
            _marks = ",".join("?" for _ in _ids)
            try:
                c.execute(
                    f"SELECT DISTINCT task_id FROM task_messages "
                    f"WHERE task_id IN ({_marks}) AND created_at > ?",
                    tuple(_ids) + (_active_cutoff,))
                active = {str(r[0]) for r in (c.fetchall() or [])}
            except Exception as _ae:
                log.warning(f"recover stale dispatched: activity query failed, "
                            f"fail-closed skip all ({len(_ids)} tasks): {_ae}")
                try:
                    from src.kernel.claim_metrics import record_rejected as _rr
                    _rr(0, "stale_activity_unreadable")
                except Exception:
                    pass
                return
            to_recover = [r for r in stale_rows if str(r[0]) not in active]
            if not to_recover:
                log.info(f"recover stale dispatched: 0/{len(stale_rows)} tasks "
                         f"(all active)")
                return
            _rids = [r for r in to_recover if r[1]]
            _rrids = {r[1] for r in _rids}
            _rmarks = ",".join("?" for _ in _rrids)
            backend_by_rid = {}
            if _rrids:
                try:
                    c.execute(f"SELECT id, name FROM agent_runtimes WHERE id IN ({_rmarks})",
                              tuple(_rrids))
                    for _rid, _name in (c.fetchall() or []):
                        _n = (_name or "").lower()
                        backend_by_rid[_rid] = (
                            "hermes" if "hermes" in _n else
                            "codearts" if "codearts" in _n else "opencode")
                except Exception:
                    pass
            detail = {}
            _dmarks = ",".join("?" for _ in to_recover)
            try:
                c.execute(
                    f"SELECT id, cwd, runtime_id, agent_type FROM agent_tasks "
                    f"WHERE id IN ({_dmarks})", tuple(r[0] for r in to_recover))
                for _tid, _cwd, _rid, _atype in (c.fetchall() or []):
                    detail[str(_tid)] = (_cwd, _rid, _atype)
            except Exception:
                pass
    except Exception as _e:
        log.warning(f"recover stale dispatched read failed: {_e}")
        return

    def _has_cwd(row) -> bool:
        _d = detail.get(str(row[0]))
        return bool(_d) and bool(_d[0])

    _without_detail = [r for r in to_recover if not _has_cwd(r)]
    if _without_detail:
        log.warning(f"recover stale dispatched: cwd unavailable for "
                    f"{len(_without_detail)}/{len(to_recover)} tasks, skip them this round")
        try:
            from src.kernel.claim_metrics import record_rejected as _rr
            _rr(0, "stale_cwd_unreadable")
        except Exception:
            pass
        to_recover = [r for r in to_recover if _has_cwd(r)]
    if not to_recover:
        return

    def _backend_of(row):
        _rid = row[1]
        return backend_by_rid.get(_rid) if _rid else None

    _unconfirmed_backend = [r for r in to_recover if _backend_of(r) is None]
    if _unconfirmed_backend:
        log.warning(f"recover stale dispatched: backend unresolved for "
                    f"{len(_unconfirmed_backend)}/{len(to_recover)} tasks, skip them this round")
        try:
            from src.kernel.claim_metrics import record_rejected as _rr
            _rr(0, "stale_backend_unresolved")
        except Exception:
            pass
        to_recover = [r for r in to_recover if _backend_of(r) is not None]
    if not to_recover:
        return

    from src.domains.runtime.engine.agent import _kill_stale_engine, _stale_engine_pids
    _stale_pids = {
        str(_tid): _stale_engine_pids(
            {"cwd": detail[str(_tid)][0], "id": _tid},
            backend_by_rid[_rid])
        for _tid, _rid, _seq, _attempts in to_recover
    }
    _probe_failed = [r for r in to_recover if _stale_pids.get(str(r[0])) is None]
    if _probe_failed:
        log.warning(f"recover stale dispatched: pid probe failed for "
                    f"{len(_probe_failed)}/{len(to_recover)} tasks, skip them this round")
        try:
            from src.kernel.claim_metrics import record_rejected as _rr
            _rr(0, "stale_probe_unreadable")
        except Exception:
            pass
        to_recover = [r for r in to_recover
                      if _stale_pids.get(str(r[0])) is not None]
    if not to_recover:
        return

    _actually_recovered = []
    with db_lock:
        c = _rt_db.cursor()
        try:
            for _tid, _rid, _seq, _attempts in to_recover:
                _d = detail[str(_tid)]
                _pool_fill = _d[2] or ""
                _att = (_attempts or 0) + 1
                c.execute(
                    "UPDATE agent_tasks SET attempts=?, "
                    "status=CASE WHEN ? >= ? THEN 'failed' ELSE 'queued' END, "
                    "runtime_id=CASE WHEN ? >= ? THEN runtime_id ELSE 0 END, "
                    "pool_tag=CASE WHEN ? < ? AND pool_tag='' "
                    "THEN ? ELSE pool_tag END, "
                    "pool_agent_type=CASE WHEN ? < ? AND pool_agent_type='' "
                    "THEN ? ELSE pool_agent_type END, "
                    "started_at=NULL, "
                    "result_text=CASE WHEN ? >= ? THEN '回收超限(dispatched 超时 50 次)' ELSE result_text END "
                    "WHERE id=? AND status='dispatched'",
                    (_att,
                     _att, _STALE_RECOVER_MAX_ATTEMPTS,
                     _att, _STALE_RECOVER_MAX_ATTEMPTS,
                     _att, _STALE_RECOVER_MAX_ATTEMPTS, _pool_fill,
                     _att, _STALE_RECOVER_MAX_ATTEMPTS, _pool_fill,
                     _att, _STALE_RECOVER_MAX_ATTEMPTS, _tid))
                if c.rowcount:
                    _actually_recovered.append(_tid)
                    if _rid:
                        release_busy_slot(_rid, cursor=c)
                    if _seq:
                        c.execute("SELECT status FROM agent_tasks WHERE id=?", (_tid,))
                        _after = c.fetchone()
                        if _after and _after[0] == "failed":
                            _sync_event_failed(
                                _seq,
                                "回收超限：dispatched 超时回收 50 次仍无有效认领，任务判死")
            _rt_db.commit()
            if _actually_recovered:
                log.info(f"recover stale dispatched: {len(_actually_recovered)}/{len(stale_rows)} "
                         f"tasks ({len(stale_rows) - len(_actually_recovered)} skipped: active)")
        except Exception as _e:
            _rt_db.rollback()
            _actually_recovered = []
            log.warning(f"recover stale dispatched failed: {_e}")

    if not _actually_recovered:
        return
    from src.domains.runtime.engine.os_adapter import TERM_GRACE_SECONDS
    _recovered_ids = {str(_tid) for _tid in _actually_recovered}
    _kill_jobs = []
    for _tid, _rid, _seq, _attempts in to_recover:
        if str(_tid) not in _recovered_ids:
            continue
        _d = detail[str(_tid)]
        _kill_jobs.append(({"cwd": _d[0], "id": _tid}, backend_by_rid[_rid],
                           _stale_pids.get(str(_tid), [])))

    def _run_kill(job):
        try:
            _kill_stale_engine(job[0], job[1], pids=job[2])
        except Exception as _ke:
            log.warning(f"recover: kill stale engine failed for task {job[0]['id']}: {_ke}")

    _workers = [threading.Thread(target=_run_kill, args=(_j,), daemon=True)
                for _j in _kill_jobs]
    for _t in _workers:
        _t.start()
    _deadline = time.monotonic() + float(TERM_GRACE_SECONDS)
    for _t in _workers:
        _t.join(max(0.0, _deadline - time.monotonic()))


def _paged_active_candidates(cursor, select_sql: str, where: str, params: tuple,
                             order_sql: str, active_issue: set, active_agent: set,
                             limit: int, label: str) -> list:
    out: list = []
    _offset = 0
    _scanned = 0
    _truncated = False
    for _page in range(_CLAIM_CANDIDATE_SCAN_PAGES):
        cursor.execute(
            f"{select_sql} WHERE {where} ORDER BY {order_sql} "
            f"LIMIT {_CLAIM_CANDIDATE_SCAN_LIMIT} OFFSET {_offset}", params)
        rows = cursor.fetchall() or []
        if not rows:
            break
        _scanned += len(rows)
        for _id, _isid, _asid in rows:
            _isid = str(_isid or "")
            if _isid:
                if _isid in active_issue:
                    continue
            elif str(_asid or "") in active_agent:
                continue
            out.append(_id)
            if len(out) >= limit:
                return out
        if len(rows) < _CLAIM_CANDIDATE_SCAN_LIMIT:
            break
        _offset += _CLAIM_CANDIDATE_SCAN_LIMIT
        if _page == _CLAIM_CANDIDATE_SCAN_PAGES - 1:
            _truncated = True
    if _truncated and len(out) < limit:
        log.warning(
            f"{label}: scan truncated scanned={_scanned} picked={len(out)} "
            f"limit={limit} page={_CLAIM_CANDIDATE_SCAN_LIMIT} "
            f"pages={_CLAIM_CANDIDATE_SCAN_PAGES}"
            f" — 队列深于扫描窗口，可调 GRAPE_CLAIM_SCAN_PAGES/GRAPE_CLAIM_SCAN_PAGE")
    return out


def _claim_scan_candidates(cursor, where: str, params: tuple, active_issue: set,
                           active_agent: set, limit: int) -> list:
    return _paged_active_candidates(
        cursor, "SELECT id, issue_session_id, agent_session_id FROM agent_tasks",
        where, params, "created_at ASC, id ASC",
        active_issue, active_agent, limit, "claim")


def _claim_runtime_candidates(runtime_id, deterministic_only: bool = False) -> list:
    try:
        with _rt_read_ctx() as c:
            active_issue, active_agent = _active_session_snapshot(c)
            _pk_sql, _pk_param = _claim_park_fragment(c)
            _limit = _CLAIM_CANDIDATE_LIMIT
            out = _claim_scan_candidates(
                c, f"runtime_id=? AND status='queued'{_pk_sql}",
                (runtime_id,) + tuple(_pk_param), active_issue, active_agent, _limit)
            if len(out) >= _limit or deterministic_only:
                return out
            _is_plugin = False
            try:
                from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
                _is_plugin = is_plugin_mode()
            except Exception:
                pass
            if _is_plugin:
                return out
            if _runtime_broadcast_enabled(c, runtime_id):
                _pool_where = "runtime_id=0 AND pool_agent_type != ''"
            else:
                _pool_where = ("runtime_id=0 AND pool_agent_type != '' "
                               "AND COALESCE(pool_engine_ids,'') NOT IN ('', '[]')")
            _pool = _claim_scan_candidates(
                c, f"{_pool_where} AND status='queued'{_pk_sql}",
                tuple(_pk_param), active_issue, active_agent, _limit + len(out))
            _seen = set(out)
            for _tid in _pool:
                if _tid in _seen:
                    continue
                out.append(_tid)
                if len(out) >= _limit:
                    break
            return out
    except Exception as _e:
        log.warning(f"claim: lock-free candidate enumeration failed: {_e}")
        return []


_CLAIM_REVIEW_COLUMNS = (
    "id", "status", "runtime_id", "pool_agent_type", "pool_engine_ids",
    "pool_engine_uids", "pool_selector", "issue_session_id", "agent_session_id",
    "user_id", "repo_key",
)
_CLAIM_REVIEW_SELECT = ", ".join(_CLAIM_REVIEW_COLUMNS)


def _claim_review_rows(cursor, ids) -> dict:
    ids = [str(_i) for _i in (ids or [])]
    if not ids:
        return {}
    _ph = ",".join("?" for _ in ids)
    cursor.execute(
        f"SELECT {_CLAIM_REVIEW_SELECT} FROM agent_tasks WHERE id IN ({_ph})",
        tuple(ids))
    return {str(r[0]): dict(zip(_CLAIM_REVIEW_COLUMNS, r))
            for r in (cursor.fetchall() or [])}


def _active_session_snapshot(cursor) -> tuple[set, set]:
    cursor.execute("SELECT issue_session_id, agent_session_id FROM agent_tasks "
                   "WHERE status IN ('dispatched','running')")
    _rows = cursor.fetchall() or []
    active_issue = {str(r[0]) for r in _rows if r[0]}
    active_agent = {str(r[1] or "") for r in _rows}
    return active_issue, active_agent


def _runtime_provider_template_ready(runtime_id) -> bool:
    try:
        _rid = int(runtime_id or 0)
    except (TypeError, ValueError):
        return True
    if _rid <= 0:
        return True
    try:
        from src.domains.mgmt.public import sandbox_template_ready
        from src.domains.runtime.public import engine_provider_template
        _pid, _eng, _tid = engine_provider_template(_rid)
    except Exception as e:
        log.warning(f"claim: provider template probe failed runtime={_rid}: {e}")
        return True
    if not (_pid and _tid):
        return True
    try:
        _ready, _reason = sandbox_template_ready(_pid, _eng, _tid)
    except Exception as e:
        log.warning(f"claim: provider template readiness probe failed "
                    f"runtime={_rid} provider={_pid}: {e}")
        return True
    if not _ready:
        log.warning(f"claim: engine {_rid} provider template not ready "
                    f"({_reason or '-'}); skip as secondary provider")
        return False
    return True


def _claim_guard_snapshot(cursor, runtime_id) -> dict:
    engine_uid = ""
    try:
        row = cursor.execute(
            "SELECT engine_uid FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
        engine_uid = (row[0] or "").strip().lower() if row else ""
    except Exception as _e:
        log.debug(f"claim: engine_uid snapshot unavailable for {runtime_id}: {_e}")
    tags: set | None = set()
    try:
        from src.domains.runtime.engine.agent_tags import load_engine_tags
        tags = set(load_engine_tags(cursor, runtime_id) or ())
    except Exception as _e:
        tags = None
        log.debug(f"claim: engine tags snapshot unavailable for {runtime_id}: {_e}")
    try:
        disk = _disk_guard_decision(cursor, "", runtime_id)
    except Exception as _e:
        log.debug(f"claim: disk snapshot unavailable for {runtime_id}: {_e}")
        disk = None
    cloud = None
    try:
        from src.domains.runtime.engine.claim_cloud_gate import cloud_claim_snapshot
        cloud = cloud_claim_snapshot(cursor, runtime_id)
    except Exception as _e:
        log.debug(f"claim: cloud gate snapshot unavailable for {runtime_id}: {_e}")
        cloud = None
    return {"engine_uid": engine_uid, "tags": tags, "disk": disk, "cloud": cloud}


def _note_cloud_skip(task_id, runtime_id, reason: str, snapshot: dict) -> None:
    """云闸门跳过一次派发时记一笔。

    原先 import 的是 `src.domains.runtime.engine.claim_metrics` —— `engine/` 下没有这个
    模块，计数器在 `src.kernel.claim_metrics`。于是 try 每次都进 except，只在 debug 级
    留一行；而里面找的 `note_cloud_gate_skip` / `note_claim_skip` 两个函数在整个仓里
    也都不存在（那层 getattr 兜底把「模块找错」和「函数没写」两个问题一起盖住了）。
    结果是 `grape_claim_rejected_total` 里永远看不到因云闸门被挡的拒绝。

    接到真实存在的计数器上：被云闸门挡下的一次派发，就是一次 claim 拒绝。
    """
    try:
        from src.kernel.claim_metrics import record_rejected
        record_rejected(runtime_id, reason)
    except Exception as _e:
        log.debug(f"claim cloud gate metric skipped: {_e}")
    log.info(f"claim guard [cloud]: engine {runtime_id} skip task {task_id} reason={reason}")


def _claim_uid_pool_allows(raw: str, engine_uid: str) -> bool:
    if not raw:
        return False
    try:
        allowed_uids = json.loads(raw)
    except Exception:
        return False
    if not isinstance(allowed_uids, list) or not allowed_uids:
        return False
    uid = (engine_uid or "").strip().lower()
    return bool(uid) and uid in [str(u or "").strip().lower() for u in allowed_uids]


def _claim_read_private_task_rows(runtime_id: int, ids: list[str]):
    try:
        placeholders = ",".join("?" * len(ids))
        with _rt_read_ctx() as c:
            rows = c.execute(
                "SELECT id, COALESCE(repo_key,''), user_id, COALESCE(agent_type,''), "
                "event_seq, COALESCE(pool_engine_ids,''), COALESCE(pool_selector,''), "
                f"COALESCE(issue_id,'') FROM agent_tasks WHERE id IN ({placeholders})",
                tuple(ids)).fetchall()
            event_seqs = [row[4] for row in rows if row[4]]
            scene_by_seq: dict = {}
            if event_seqs:
                seq_ph = ",".join("?" * len(event_seqs))
                for seq, scene_id in c.execute(
                        f"SELECT seq, COALESCE(scene_id,'') FROM events "
                        f"WHERE seq IN ({seq_ph})", tuple(event_seqs)).fetchall():
                    scene_by_seq[seq] = str(scene_id or "")
        return rows, scene_by_seq
    except Exception as e:
        log.warning(f"claim: private repo preflight read failed runtime={runtime_id}: {e}")
        return None


def _claim_private_repo_auth_results(runtime_id: int, private_rows,
                                     scene_by_seq: dict) -> dict[str, str]:
    from src.domains.runtime.engine.repo_dispatch_policy import (
        REASON_PRIVATE_REPO_UNAVAILABLE,
        REASON_PRIVATE_REPO_UNBOUND,
        _member_private_repo_auth_reason,
        private_repo_loop_scene,
        private_repo_runtime_member,
    )
    member = private_repo_runtime_member(runtime_id)
    repo_set_cache: dict = {}
    scene_cache: dict = {}
    auth_cache: dict = {}
    results: dict[str, str] = {}
    for row in private_rows:
        task_id = str(row[0])
        repo_key = str(row[1] or "")
        task_user_id = row[2] or 0
        agent_type = str(row[3] or "")
        event_seq = row[4] or 0
        pool_eids = str(row[5] or "")
        pool_sel = str(row[6] or "")
        task_issue_id = str(row[7] or "")
        scene_id = scene_by_seq.get(event_seq, "") if event_seq else ""
        if not scene_id:
            scene_key = (repo_key, task_issue_id)
            if scene_key not in scene_cache:
                scene_cache[scene_key] = private_repo_loop_scene(
                    repo_key, issue_id=task_issue_id)
            scene_id, scene_uid, scene_err = scene_cache[scene_key]
            if scene_err:
                results[task_id] = scene_err
                continue
            if not scene_id:
                results[task_id] = REASON_PRIVATE_REPO_UNBOUND
                continue
            if not task_user_id and scene_uid:
                task_user_id = scene_uid
        if not member:
            results[task_id] = REASON_PRIVATE_REPO_UNAVAILABLE
            continue
        auth_key = (repo_key, scene_id, agent_type, task_user_id or 0,
                    pool_eids, pool_sel)
        if auth_key not in auth_cache:
            auth_cache[auth_key] = _member_private_repo_auth_reason(
                member, repo_key, user_id=task_user_id or 0,
                repo_sets=repo_set_cache, enforce_loop=True, scene_id=scene_id,
                agent_type=agent_type, pool_engine_ids=pool_eids,
                pool_selector=pool_sel)
        results[task_id] = auth_cache[auth_key]
    return results


def _claim_private_repo_preflight(runtime_id: int, task_ids) -> dict[str, str]:
    from src.domains.runtime.engine.repo_dispatch_policy import (
        REASON_PRIVATE_REPO_UNAVAILABLE,
        repo_is_private,
    )
    ids = [str(t) for t in (task_ids or []) if t]
    result = {tid: "" for tid in ids}
    if not ids:
        return result
    read = _claim_read_private_task_rows(runtime_id, ids)
    if read is None:
        return {tid: REASON_PRIVATE_REPO_UNAVAILABLE for tid in ids}
    rows, scene_by_seq = read
    private_repos: dict = {}
    for row in rows:
        repo_key = str(row[1] or "")
        if repo_key and repo_key not in private_repos:
            private_repos[repo_key] = repo_is_private(repo_key)
    private_rows = [row for row in rows if private_repos.get(str(row[1] or ""))]
    if not private_rows:
        return result
    try:
        result.update(_claim_private_repo_auth_results(
            runtime_id, private_rows, scene_by_seq))
    except Exception as e:
        log.warning(f"claim: private repo preflight guard failed runtime={runtime_id}: {e}")
        return {tid: REASON_PRIVATE_REPO_UNAVAILABLE for tid in ids}
    return result


def _private_repo_claim_allows(task_id: str, preflight: dict[str, str]) -> bool:
    return (preflight or {}).get(str(task_id)) == ""


def _claim_row_skip_reason(row, runtime_id, allow_broadcast: bool, snapshot: dict) -> str:
    from src.domains.runtime.engine.claim_gate import task_block_reason
    _decision = snapshot.get("disk")
    _block = task_block_reason(
        row, runtime_id, allow_broadcast=allow_broadcast,
        engine_uid=snapshot.get("engine_uid") or "",
        tags=snapshot.get("tags"),
        disk_blocked=bool(_decision and _decision[2]),
        provider_template_ready=snapshot.get("provider_template_ready"))
    if not _block.allowed:
        return _block.reason
    task_id = row.get("id")
    try:
        from src.domains.runtime.engine.claim_cloud_gate import cloud_skip_reason
        _cloud_reason = cloud_skip_reason(snapshot.get("cloud"), row)
        if _cloud_reason:
            _note_cloud_skip(task_id, runtime_id, _cloud_reason, snapshot)
            return _cloud_reason
    except Exception as _swallow_e:
        log.warning(f"_claim_row_skip_reason: cloud gate swallowed: {_swallow_e}")
        _record_swallowed("service._claim_row_skip_reason.cloud")
    _isid = str(row.get("issue_session_id") or "")
    _asid = str(row.get("agent_session_id") or "")
    if _isid:
        if _isid in (snapshot.get("active_issue") or set()):
            return "session"
    elif _asid in (snapshot.get("active_agent") or set()):
        return "session"
    return ""


def _claim_prepare_candidates(runtime_id, candidate_ids) -> tuple[list, dict, dict]:
    candidate_ids = list(candidate_ids or [])
    if not candidate_ids:
        return [], {}, {}
    try:
        with _rt_read_ctx() as c:
            rows = _claim_review_rows(c, candidate_ids)
            allow_broadcast = _runtime_broadcast_enabled(c, runtime_id)
            snapshot = _claim_guard_snapshot(c, runtime_id)
            active_issue, active_agent = _active_session_snapshot(c)
    except Exception as _e:
        log.warning(f"claim: lock-free candidate prefetch failed: {_e}")
        return [], {}, {}
    snapshot = dict(snapshot)
    snapshot["active_issue"] = active_issue
    snapshot["active_agent"] = active_agent
    if any(int((_r or {}).get("runtime_id") or 0) == 0 for _r in rows.values()):
        snapshot["provider_template_ready"] = _runtime_provider_template_ready(runtime_id)
    if snapshot.get("disk"):
        _note_disk_decision(candidate_ids[0], runtime_id, snapshot["disk"])
    try:
        eligible = []
        _llm_blocked = []
        for _tid in candidate_ids:
            _row = rows.get(str(_tid))
            _reason = _claim_row_skip_reason(_row, runtime_id, allow_broadcast, snapshot)
            if _reason:
                if _reason == "cloud_llm_unavailable":
                    _llm_blocked.append((_tid, _row))
                continue
            eligible.append(_tid)
        if _llm_blocked:
            try:
                from src.domains.runtime import public as _rt_public
                _snap = snapshot.get("cloud") or {}
                for _tid, _row in _llm_blocked:
                    _rt_public.mark_task_llm_blocked(
                        str(_tid),
                        reason=str(((_snap.get("llm_reasons") or {}).get(str(_tid)))
                                   or "no_user_credential"),
                        message="该任务没有可用 LLM 凭据：未被领取，配置后自动恢复",
                        hint="在用户/仓库/系统 LLM 凭据区配置对应 engine 或 common 凭据",
                        source="",
                        engine_type=str(_snap.get("engine_type") or ""),
                        mode=str(_snap.get("mode") or "user"))
            except Exception as _be:
                log.warning(f"claim: llm blocked marker failed: {_be}")
    except Exception as _e:
        log.warning(f"claim: lock-free candidate prefilter failed: {_e}")
        return [], {}, {}
    return eligible, rows, snapshot


def claim(runtime_id, expected_task_id=None, expected_event_seq=None, deterministic_only: bool = False) -> dict | None:
    """claim 的锁口径归因与服务端闸口径。
    Issue #3927（审查 R5）：claim 的锁口径归因——`lock_owner("claim")` 使
    db_lock 的慢等待/持有指标可按 claim 与 complete/update_task_status 区分，
    灰度前据此确认 17–50s 排队命中的是哪把锁/哪个 owner。

    Issue #6734（双重校验）：本入口对引擎维度的容量不设服务端闸——直接 claim 是
    worker 主动按 runtime_id 取活，worker 自身按 `agent_runtimes.max_concurrent` 只领
    到自己槽位内的任务（领多丢弃由上方 stale-dispatched 回收兜底）；定向/绑定任务由
    派发侧 engine_select 选引擎时已按空槽过滤。跨引擎的 worker（凭据）维度无法由单个
    worker 自控，故本入口在此补 `_worker_saturated` 闸；claim_by_tag 则由引擎闸 + worker
    闸共同构成双重校验。
    """
    from src.kernel.lock_instrument import lock_owner
    _recover_stale_dispatched()
    _claim_candidates: list = []
    _claim_snapshot: dict = {}
    if expected_task_id is None:
        _claim_candidates = _claim_runtime_candidates(runtime_id, deterministic_only)
        _claim_candidates, _, _claim_snapshot = _claim_prepare_candidates(
            runtime_id, _claim_candidates)
    _claim_priv_preflight = _claim_private_repo_preflight(
        runtime_id,
        [expected_task_id] if expected_task_id is not None else _claim_candidates)
    with lock_owner("claim"), db_lock:
        c = _rt_db.cursor()
        try:
            if _runtime_upgrading_block_reason(c, runtime_id):
                return None
            from src.domains.runtime.engine.claim_gate import engine_claim_block
            _egate = engine_claim_block(c, runtime_id, check_executor=False,
                                        check_capacity=False)
            if not _egate.allowed:
                try:
                    from src.kernel.claim_metrics import record_rejected as _rec_rej
                    _rec_rej(runtime_id, _egate.reason)
                except Exception as _me:
                    log.debug(f"claim gate: reject metric failed for {runtime_id}: {_me}")
                _log_claim_reject_throttled(
                    runtime_id, _egate.reason,
                    detail=(f", {_egate.detail}" if _egate.detail else ""))
                return None
            if _claim_capacity_gate(c, runtime_id):
                _rt_db.commit()
                return None
            try:
                _bound = (expected_task_id is not None
                          or expected_event_seq is not None
                          or bool(deterministic_only))
                if not _env_visibility_allows(runtime_id, cursor=c, bound=_bound):
                    return None
            except Exception as _eve:
                log.warning(f"claim: env visibility gate failed for {runtime_id}: {_eve}")
            _allow_broadcast = _runtime_broadcast_enabled(c, runtime_id)
            if expected_task_id is not None or _allow_broadcast:
                _pool_match_sql = "(runtime_id=? OR (COALESCE(runtime_id,0)=0 AND pool_agent_type != ''))"
            else:
                _pool_match_sql = "runtime_id=?"

            # provider 容量闸（云沙箱引擎）——容量满则本轮不认领：不写
            # runtime_id、不增 attempts，任务保持 queued 由池内有容量的引擎认领。
            # 未配置 provider / 计数异常 → fail-open 放行（由执行层流控兜底）。
            # 放在兜底回收之后：容量满不应减少陈旧 dispatched 任务的回收机会。
            if _claim_capacity_gate(c, runtime_id):
                # 本段之前可能已有兜底回收写入 → 显式提交（与既有「无候选」分支同口径）
                _rt_db.commit()
                return None
            # worker（凭据）级总并发闸。同凭据下全部引擎合计到上限即
            # 本轮不认领，任务留队列；credential_id=0/未配置上限 → 不生效。
            try:
                c.execute("SELECT credential_id FROM agent_runtimes WHERE id=?",
                          (runtime_id,))
                _wcred = c.fetchone()
                _wcid = int(_wcred[0] or 0) if _wcred else 0
            except Exception as _wce:
                # fail-closed — credential read failure must not
                # bypass worker concurrency gate; task stays queued.
                log.warning(f"claim: credential_id read failed for "
                            f"runtime={runtime_id}, fail-closed: {_wce}")
                _rt_db.commit()
                return None
            if _wcid and _worker_saturated(c, _wcid):
                _rt_db.commit()
                return None
            # 容量预检停放未到期的任务不参与 FIFO 认领（退避不占认领线程）。
            # bound claim（expected_task_id）是许可链对号入座，不走该过滤。
            _pk_sql, _pk_param = _claim_park_fragment(c)
            if expected_task_id is not None:
                c.execute(f"""
                    SELECT id FROM agent_tasks
                    WHERE id=? AND event_seq=? AND status='queued'
                      AND {_pool_match_sql}
                      AND {_session_serial_guard_sql('agent_tasks', 'a2')}
                    LIMIT 1
                """, (expected_task_id, expected_event_seq, runtime_id))
                row = c.fetchone()
                if not row:
                    db.commit()
                    return None
                c.execute("SELECT pool_engine_ids FROM agent_tasks WHERE id=?", (row[0],))
                _pe_row = c.fetchone()
                if _pe_row and _pe_row[0]:
                    try:
                        _allowed = json.loads(_pe_row[0])
                        if _allowed and runtime_id not in _allowed:
                            if _pool_filter_allows_uid(c, row[0], runtime_id):
                                _allowed = None
                        if _allowed and runtime_id not in _allowed:
                            db.commit()
                            return None
                    except Exception as _swallow_e:
                        log.warning(f"claim: swallowed exception: {_swallow_e}")
                        _record_swallowed("service.claim")
                task_id = row[0]
            else:
                _candidate_ids = _claim_candidates
                if not _candidate_ids:
                    _rt_db.commit()
                    return None

            _is_bound = expected_task_id is not None
            _cand = [task_id] if _is_bound else _candidate_ids[:_CLAIM_CANDIDATE_LIMIT]
            if not _is_bound:
                _lock_rows = _claim_review_rows(c, _cand)
                _active_issue, _active_agent = _active_session_snapshot(c)
                _lock_snapshot = dict(_claim_snapshot)
                _lock_snapshot["active_issue"] = _active_issue
                _lock_snapshot["active_agent"] = _active_agent
            claimed = False
            _evt_seq = None
            for task_id in _cand:
                if not _private_repo_claim_allows(task_id, _claim_priv_preflight):
                    if _is_bound:
                        db.commit()
                        return None
                    continue
                if _is_bound:
                    from src.domains.runtime.engine.claim_gate import task_claim_block
                    _tblock = task_claim_block(c, runtime_id, task_id,
                                               allow_broadcast=_allow_broadcast)
                    if not _tblock.allowed:
                        log.info(f"claim: bound task {task_id} not claimable "
                                 f"({_tblock.reason}), reject")
                        db.commit()
                        return None
                    try:
                        from src.domains.runtime.engine.claim_cloud_gate import (
                            cloud_claim_snapshot as _ccs, cloud_skip_reason as _csr)
                        _csnap = _ccs(c, runtime_id)
                        if _csnap:
                            _brow = _claim_review_rows(c, [task_id]).get(str(task_id)) or {}
                            if _csr(_csnap, _brow):
                                _note_cloud_skip(task_id, runtime_id,
                                                 _csr(_csnap, _brow), {"cloud": _csnap})
                                db.commit()
                                return None
                    except Exception as _cge:
                        log.debug(f"claim: bound cloud gate skipped: {_cge}")
                else:
                    if _claim_row_skip_reason(
                            _lock_rows.get(str(task_id)), runtime_id,
                            _allow_broadcast, _lock_snapshot):
                        continue
                _qbc_sql, _qbc_param = _queued_baseline_clear_fragment()
                _park_sql = "" if _is_bound else _pk_sql
                _park_param = () if _is_bound else tuple(_pk_param)
                c.execute(
                    "UPDATE agent_tasks SET status='running', runtime_id=?, started_at=?"
                    + _qbc_sql + " WHERE id=? AND status='queued'" + _park_sql,
                    (runtime_id, datetime.now(timezone.utc).isoformat()) + _qbc_param
                    + (task_id,) + _park_param)
                claimed = c.rowcount > 0
                if claimed:
                    try:
                        from src.domains.runtime.engine.checkpoint import clear_tool_progress
                        clear_tool_progress(task_id)
                    except Exception as _cte:
                        log.debug(f"claim: clear tool progress skipped for {task_id}: {_cte}")
                    try:
                        from src.domains.runtime.engine import backend_health as _bh_half2
                        _bh_half2.note_claim_started(c, runtime_id)
                    except Exception as _bhe:
                        log.debug(f"claim: half-open mark failed for {runtime_id}: {_bhe}")
                    refresh_busy_snapshot(runtime_id, cursor=c)
                    try:
                        c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
                        _evt_seq = c.fetchone()
                    except Exception as _ee:
                        log.warning(f"claim: sync event running failed for task {task_id}: {_ee}")
                    break
            _rt_db.commit()
        except Exception as e:
            log.warning(f"claim failed: {e}")
            _rt_db.rollback()
            return None
        if not claimed:
            return None

        _ev = locals().get("_evt_seq")
        if _ev and _ev[0]:
            try:
                _rt_db.cursor().execute(
                    "UPDATE events SET status='running', completed_at='' "
                    "WHERE seq=? AND status IN ('pending','running')",
                    (_ev[0],))
                _rt_db.commit()
            except Exception as _ee:
                log.warning(f"claim: sync event running failed for task {task_id}: {_ee}")
                try:
                    _rt_db.rollback()
                except Exception as _swallow_e:
                    log.warning(f"claim: swallowed exception: {_swallow_e}")
                    _record_swallowed("service.claim")
            try:
                from src.domains.runtime.event_store import record_dispatch_receipt
                from src.domains.runtime.pipeline.dispatch_closure import (
                    RECEIPT_PICKED, RECEIPT_STARTED)
                record_dispatch_receipt(_ev[0], [RECEIPT_PICKED, RECEIPT_STARTED])
            except Exception as _re:
                log.warning(f"claim: dispatch receipt failed seq={_ev[0]}: {_re}")
        task = _backfill_claim_event_type(get_task(task_id), "claim")
        if task:
            task["status"] = "running"
            try:
                _isid = task.get("issue_session_id") or ""
                _sid = task.get("runtime_session_id") or ""
                if _isid and _sid:
                    _eng_name = ""
                    with db_lock:
                        c.execute("SELECT name FROM agent_runtimes WHERE id=?", (runtime_id,))
                        _er = c.fetchone()
                        _eng_name = (_er[0] or "") if _er else ""
                    with db_lock:
                        c.execute("SELECT session_engine FROM issue_agent_session WHERE id=?", (_isid,))
                        _sr = c.fetchone()
                    _ptr_engine = (_sr[0] or "") if _sr else ""
                    if _eng_name and _ptr_engine and _ptr_engine != _eng_name:
                        task["runtime_session_id"] = ""
                        _warned = False
                        try:
                            from src.domains.runtime.engine import backend_health as _bh_cross2
                            _warned = _bh_cross2.note_cross_engine(
                                task_id, runtime_id, _eng_name, _ptr_engine)
                        except Exception as _bhe:
                            log.debug(f"claim: cross-engine metric failed: {_bhe}")
                        if not _warned:
                            log.info(f"claim: drop cross-engine session pointer "
                                     f"(ptr={_ptr_engine} engine={_eng_name} task={task_id})")
            except Exception as e:
                log.warning(f"claim session engine guard failed: {e}")
            if task.get("event_seq"):
                try:
                    from src.domains.runtime.engine.instances import runtime_instance_name as _rin
                    with db_lock:
                        c = _rt_db.cursor()
                        c.execute("UPDATE events SET runtime=? WHERE seq=?",
                                  (_rin(runtime_id), task["event_seq"]))
                        _rt_db.commit()
                except Exception as e:
                    log.warning(f"claim backfill event runtime failed: {e}")
        from src.domains.runtime.engine.instances import runtime_instance_name
        log.info(f"claim: runtime_id={runtime_id}({runtime_instance_name(runtime_id)}) task={task_id}")
        if task and (task.get("repo_gitcode_token") or ""):
            try:
                _rk = task.get("repo_key") or ""
                if _rk:
                    from src.kernel.token_resolver import TokenResolver
                    from src.domains.mgmt.public import create_provider_from_repo_key
                    _provider = create_provider_from_repo_key(_rk)
                    _resolver = TokenResolver(_provider)
                    for _strategy in _resolver.strategies:
                        if _strategy._fetch(_rk) and _strategy._is_expired(_rk):
                            _fresh_token = _resolver.get_token(_rk)
                            if not _fresh_token:
                                try:
                                    _fresh_token = _get_task_token(task) or ""
                                except Exception as _fte:
                                    log.warning(f"claim: task {task_id} token renew fallback failed: {_fte}")
                            task["repo_gitcode_token"] = _fresh_token
                            if not _fresh_token:
                                log.warning(f"claim: task {task_id} token expired and cannot be renewed → empty token injected")
                            else:
                                log.info(f"claim: task {task_id} token expired, renewed before injection")
                            break
            except Exception as _te:
                log.warning(f"claim: token freshness check failed for task {task_id}: {_te}")
        if task and not (task.get("repo_gitcode_token") or ""):
            try:
                task["repo_gitcode_token"] = _get_task_token(task)
            except Exception as _te:
                log.warning(f"claim: inject token failed for task {task_id}: {_te}")
        if task:
            try:
                _tk = sync_task_session_token(task_id, renew_window=_SESSION_TOKEN_RENEW_WINDOW)
                if _tk:
                    _renew_desc = (f"{_SESSION_TOKEN_RENEW_WINDOW}s"
                                   if _SESSION_TOKEN_RENEW_WINDOW is not None else "disabled")
                    apply_synced_session_token(task, _tk)
                    log.info(f"claim: task {task_id} session token fresh "
                             f"(renewed if expiring within {_renew_desc})")
            except Exception as _tke:
                log.warning(f"claim: session token renew failed for task {task_id}: {_tke}")
        try:
            from src.domains.insight.public import record_task_dispatched
            if task:
                _queue_wait = -1
                if task.get("created_at"):
                    try:
                        _created = datetime.fromisoformat(task["created_at"])
                        _queue_wait = (datetime.now(timezone.utc) - _created).total_seconds()
                    except Exception:
                        pass
                record_task_dispatched(task_id, task.get("event_type") or task.get("agent_type") or "other",
                                       runtime_id, _queue_wait)
        except Exception:
            pass
        return task


def _db_lock_held() -> bool:
    try:
        from src.kernel.db_registry import db_lock_held as _kernel_held
        return _kernel_held()
    except Exception as _e:
        log.debug(f"db_lock ownership probe unavailable: {_e}")
        return False


@contextlib.contextmanager
def _locked_rt_cursor():
    with db_lock:
        yield _rt_db.cursor()


def _rt_read_ctx():
    try:
        from src.kernel import db_registry as _dbreg_gs
        if (_rt_db is _DEFAULT_RT_DB and _dbreg_gs.uses_own_dsn("runtime")
                and not _db_lock_held()):
            from src.kernel.db_registry import read_cursor_for as _rt_read_cursor
            return _rt_read_cursor("runtime")
    except Exception as _e:
        log.debug(f"read cursor path probe failed: {_e}")
    return _locked_rt_cursor()


def get_task(task_id) -> dict | None:
    with _rt_read_ctx() as c:
        _cols = [x for x in _TASK_COLUMNS_LIST if x in _table_columns("agent_tasks")]
        c.execute(
            f"SELECT {', '.join(f't.{col}' for col in _cols)}, "
            f"r.provider as sandbox_provider, r.runtime_type, r.runtime_info, r.name as runtime_name "
            f"FROM agent_tasks t "
            f"LEFT JOIN agent_runtimes r ON t.runtime_id = r.id "
            f"WHERE t.id=?",
            (task_id,))
        row = c.fetchone()
    if not row:
        return None
    _t = dict(zip(_cols + ["sandbox_provider", "runtime_type", "runtime_info", "runtime_name"], row))
    try:
        from src.domains.runtime.engine.env_extra_security import decrypt_env_extra_with_status
        if isinstance(_t.get("env_extra"), str) and _t["env_extra"]:
            _t["env_extra"], _env_err = decrypt_env_extra_with_status(
                _t["env_extra"], task_id=_t.get("id") or task_id,
                agent_type=_t.get("agent_type") or "",
                credential_id=lambda: runtime_credential_id(_t.get("runtime_id")))
            if _env_err:
                _t["env_extra_error"] = _env_err
    except Exception:
        pass
    return _t


def lookup_task_by_event_seq(runtime_id, expected_event_seq) -> dict | None:
    try:
        _rid = int(runtime_id or 0)
        _seq = int(expected_event_seq or 0)
    except (TypeError, ValueError):
        return None
    if _rid <= 0 or _seq <= 0:
        return None
    with _rt_read_ctx() as c:
        c.execute(
            "SELECT id, issue_id, event_seq, agent_type, created_at FROM agent_tasks "
            "WHERE runtime_id=? AND event_seq=? LIMIT 1",
            (_rid, _seq))
        row = c.fetchone()
    if not row:
        return None
    return {"task_id": row[0], "issue_id": row[1], "event_seq": row[2],
            "agent_type": row[3], "created_at": row[4]}


def get_task_status_view(task_id) -> dict | None:
    with _rt_read_ctx() as c:
        _cols = [x for x in _STATUS_VIEW_COLUMNS if x in _table_columns("agent_tasks")]
        c.execute(
            f"SELECT {', '.join(_cols)} FROM agent_tasks WHERE id=?",
            (task_id,))
        row = c.fetchone()
    if not row:
        return None
    _row = dict(zip(_cols, row))
    return {
        "id": _row.get("id"),
        "status": _row.get("status"),
        "result_text": _row.get("result_text") or "",
        "exit_code": _row.get("exit_code"),
        "errors": _row.get("errors") or "",
        "created_at": _row.get("created_at"),
        "started_at": _row.get("started_at"),
        "completed_at": _row.get("completed_at"),
    }


def _has_verified_executor(probe_status: str, worker_version: str,
                           credential_id: int = 0, installed=None, healthy=None,
                           backend_status: str = "", cooldown_gate_passed: bool = False,
                           status=None, last_seen_at=None) -> bool:
    _ps = (probe_status or "").strip().lower()
    _bs = (backend_status or "").strip().lower()
    from src.domains.runtime.engine.health import (
        PROBE_FAILURE_STATUSES as _probe_fail,
        is_concurrent_occupied as _is_concurrent,
    )
    if not _is_concurrent(_ps) and (_ps in _probe_fail or _ps in ("degraded", "unavailable")):
        _local_degraded_ok = (_ps == "degraded" and not (credential_id or 0)
                              and bool(installed) and healthy is not False)
        if not _local_degraded_ok:
            return False
    if _bs in ("degraded", "unavailable"):
        if not cooldown_gate_passed:
            return False
    if healthy is not None and not bool(healthy):
        return False
    if installed is not None and not int(installed or 0):
        return False
    if not (credential_id or 0):
        return bool(installed) and bool(healthy)
    return bool(worker_version) or _ps not in ("pending",)


def _normalize_task_priority_map(raw) -> dict[int, int]:
    if not raw:
        return {}
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except Exception:
            return {}
    try:
        from src.domains.mgmt.pipeline_config import normalize_engine_priorities
        _canon = normalize_engine_priorities(data)
    except Exception:
        return {}
    out: dict[int, int] = {}
    for _k, _p in _canon.items():
        try:
            _eid = int(_k)
        except (TypeError, ValueError):
            log.warning("normalize_task_priority_map: skip non-numeric engine id %r", _k)
            continue
        if _eid > 0:
            out[_eid] = _p
    return out


def _task_queued_age_seconds(created_at) -> float:
    if not created_at:
        return 0
    try:
        _s = str(created_at).strip().replace("Z", "+00:00")
        _dt = datetime.fromisoformat(_s)
        if _dt.tzinfo is None:
            _dt = _dt.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - _dt).total_seconds())
    except Exception:
        return 0


def _engine_claimable_now(cursor, engine_id: int, task_tag: str, task_repo: str,
                          task_uid: int, capacity_cache: dict | None = None) -> bool:
    try:
        cursor.execute("SELECT probe_status, credential_id, installed, healthy, "
                       "status, last_seen_at FROM agent_runtimes WHERE id=?", (engine_id,))
        _pv = cursor.fetchone()
        _probe_status = (_pv[0] or "") if _pv else ""
        _cred_id = (_pv[1] or 0) if _pv else 0
        _installed = _pv[2] if _pv else None
        _healthy_flag = _pv[3] if _pv else None
        _status = (_pv[4] if _pv and len(_pv) > 4 else None)
        _last_seen = (_pv[5] if _pv and len(_pv) > 5 else None)
        from src.domains.runtime.engine.health import (
            upgrading_claim_block_reason as _upgrading_block_reason)
        if _upgrading_block_reason(_status, _last_seen,
                                   stale_seconds=_RUNTIME_STALE_SECONDS):
            return False
        _worker_version = ""
        try:
            cursor.execute("SELECT worker_version FROM agent_runtimes WHERE id=?", (engine_id,))
            _wv = cursor.fetchone()
            _worker_version = (_wv[0] or "") if _wv else ""
        except Exception:
            _worker_version = ""
        if not _has_verified_executor(_probe_status, _worker_version,
                                       credential_id=_cred_id,
                                       installed=_installed, healthy=_healthy_flag,
                                       status=_status, last_seen_at=_last_seen):
            return False
    except Exception:
        return False
    try:
        if not _check_pool_engines_reachable(
                [engine_id], task_tag or "", task_repo or "", task_user_id=task_uid or 0):
            return False
    except Exception:
        return False
    try:
        from src.domains.runtime.engine.health_scorer import is_healthy as _is_engine_healthy
        if not _is_engine_healthy(engine_id, force_refresh=True):
            return False
    except Exception as _he:
        log.warning(f"claim guard [priority]: health check failed for engine {engine_id}: {_he}, "
                    f"treat as not claimable")
        return False
    try:
        if not _engine_has_free_slot(cursor, engine_id, fail_open=False):
            return False
    except Exception:
        return False
    try:
        if _engine_claim_capacity_state(cursor, engine_id, capacity_cache)[0]:
            return False
    except Exception as _swallow_e:
        log.warning(f"_engine_claimable_now: swallowed exception: {_swallow_e}")
        _record_swallowed("service._engine_claimable_now")
    return True


def _claim_priority_gate(cursor, task_id: str, runtime_id: int) -> tuple[bool, str]:
    try:
        if "engine_priorities" not in _table_columns("agent_tasks"):
            return False, ""
        cursor.execute(
            "SELECT engine_priorities, pool_engine_ids, created_at, pool_tag, repo_key, user_id "
            "FROM agent_tasks WHERE id=?", (task_id,))
        _row = cursor.fetchone()
        if not _row:
            return False, ""
        pmap = _normalize_task_priority_map(_row[0])
        if not pmap:
            return False, ""
        _age = _task_queued_age_seconds(_row[2])
        if _age >= _STALE_QUEUED_THRESHOLD:
            return False, (f"claim guard [priority]: bypass task={task_id} runtime={runtime_id} "
                           f"queued {int(_age)}s >= {_STALE_QUEUED_THRESHOLD}s, ignore priority")
        _pool_ids: set[int] = set()
        try:
            _pool_raw = json.loads(_row[1]) if _row[1] else []
            if isinstance(_pool_raw, list):
                _pool_ids = {int(_x) for _x in _pool_raw
                             if isinstance(_x, (int, str)) and str(_x).strip().isdigit()}
        except Exception:
            _pool_ids = set()
        if _pool_ids:
            pmap = {eid: p for eid, p in pmap.items() if eid in _pool_ids}
            if not pmap:
                return False, ""
        _task_tag = _row[3] or ""
        _task_repo = _row[4] or ""
        _task_uid = _row[5] or 0
        _own_p = pmap.get(runtime_id, ENGINE_PRIORITY_DEFAULT)
        _cap_cache: dict = {}
        for _eid in sorted(pmap, key=lambda _e: (pmap[_e], _e)):
            _p = pmap[_eid]
            if _p >= _own_p:
                continue
            if _engine_claimable_now(cursor, _eid, _task_tag, _task_repo, _task_uid,
                                     capacity_cache=_cap_cache):
                return True, (
                    f"claim guard [priority]: skip task={task_id} for runtime={runtime_id} "
                    f"(p={_own_p}) — engine {_eid}(p={_p}) reachable and not full")
        return False, ""
    except Exception as _e:
        log.warning(f"claim guard [priority]: check failed for task={task_id} runtime={runtime_id}: {_e}")
        return False, ""


def _takeover_placeholder_row(cursor, task_id: str) -> dict | None:
    from src.domains.runtime.engine.takeover_window import (
        PLACEHOLDER_EVENT_TYPE, PLACEHOLDER_SELECT_SQL,
    )
    try:
        cursor.execute(
            f"SELECT {PLACEHOLDER_SELECT_SQL} FROM agent_tasks WHERE id=? AND event_type=?",
            (task_id, PLACEHOLDER_EVENT_TYPE))
        row = cursor.fetchone()
    except Exception:
        return None
    if not row:
        return None
    cols = [d[0] for d in (cursor.description or [])]
    return dict(zip(cols, row))


def _env_float(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, ""))
        return v if v > 0 else default
    except (TypeError, ValueError):
        return default


_STAGE_CACHE_TTL_SECONDS = _env_float("GRAPE_STAGE_CACHE_TTL_SECONDS", 5.0)
_STAGE_CACHE_MAX_ENTRIES = int(os.environ.get("GRAPE_STAGE_CACHE_MAX_ENTRIES") or 1024)
_STAGE_CACHE: dict[tuple[str, str], tuple[float, str]] = {}
_STAGE_CACHE_LOCK = threading.Lock()


def _current_stage_for_claim(repo_key: str, issue_id, allow_remote: bool = True) -> str:
    cache_key = (str(repo_key or ""), str(issue_id or ""))
    now = time.monotonic()
    with _STAGE_CACHE_LOCK:
        hit = _STAGE_CACHE.get(cache_key)
        if hit and now - hit[0] < _STAGE_CACHE_TTL_SECONDS:
            return hit[1]
    if not allow_remote:
        return ""
    try:
        from src.api.session_store import get_issue_stage
        st = get_issue_stage(repo_key, issue_id) or {}
        stage = str(st.get("stage") or "")
    except Exception as _se:
        log.warning(f"claim_by_tag: read issue stage failed {repo_key}/{issue_id}: {_se}")
        stage = ""
    with _STAGE_CACHE_LOCK:
        if len(_STAGE_CACHE) >= _STAGE_CACHE_MAX_ENTRIES:
            _expired = [k for k, v in _STAGE_CACHE.items()
                        if now - v[0] >= _STAGE_CACHE_TTL_SECONDS]
            for _k in _expired:
                _STAGE_CACHE.pop(_k, None)
            while len(_STAGE_CACHE) >= _STAGE_CACHE_MAX_ENTRIES:
                _STAGE_CACHE.pop(next(iter(_STAGE_CACHE)), None)
        _STAGE_CACHE[cache_key] = (now, stage)
    return stage


_CLAIM_CANDIDATE_LIMIT = max(1, int(os.environ.get("GRAPE_CLAIM_CANDIDATE_LIMIT", "20")))
_CLAIM_CANDIDATE_SCAN_LIMIT = max(1, int(os.environ.get("GRAPE_CLAIM_SCAN_PAGE", "200")))
_CLAIM_CANDIDATE_SCAN_PAGES = max(1, int(os.environ.get("GRAPE_CLAIM_SCAN_PAGES", "5")))
_PLACEHOLDER_STAGE_PREFETCH_MAX = max(0, int(os.environ.get("GRAPE_CLAIM_STAGE_PREFETCH_MAX", "8")))


def _claim_candidate_sql(tag: str, scope: str, owner_id: str, owner_name: str, cursor,
                         ph_guard_t: str, ph_guard: str, limit: int, uid_hint: int = 0,
                         repos: tuple = ()):
    _tag_match = ("(t.pool_tag!='' AND COALESCE(t.runtime_id,0)=0)" if tag == "all"
                  else "(t.pool_tag=? AND COALESCE(t.runtime_id,0)=0)")
    _tag_match_noprefix = ("(pool_tag!='' AND COALESCE(runtime_id,0)=0)" if tag == "all"
                           else "(pool_tag=? AND COALESCE(runtime_id,0)=0)")
    params: list = [] if tag == "all" else [tag]
    if scope == "repo":
        _match_ph, _match_args = _claim_repo_match(_claim_repo_set(owner_id, repos))
        params.extend(_match_args)
        return (
            "SELECT t.id FROM agent_tasks t "
            f"WHERE {_tag_match} AND t.status='queued'{ph_guard_t} "
            f"AND {_claim_repo_key_expr('t')} IN ({_match_ph}) "
            f"AND {_session_serial_guard_sql('t', 'a2')} "
            f"ORDER BY t.created_at ASC LIMIT {int(limit)}"
        ), params
    if scope == "user":
        uid = str(uid_hint or "").strip()
        if not uid or uid == "0":
            from src.domains.mgmt import public as _mgmt_public_uid
            uid = str(_mgmt_public_uid.account_id_by_username_ci_any(
                owner_name, cursor=cursor) or "")
        params.append(uid)
        return (
            "SELECT t.id FROM agent_tasks t "
            f"WHERE {_tag_match} AND t.status='queued'{ph_guard_t} AND t.user_id=? "
            "AND (COALESCE(t.pool_engine_ids,'') NOT IN ('', '[]') "
            "OR COALESCE(t.pool_engine_uids,'') NOT IN ('', '[]')) "
            f"AND {_session_serial_guard_sql('t', 'a2')} "
            f"ORDER BY t.created_at ASC LIMIT {int(limit)}"
        ), params
    return (
        "SELECT id FROM agent_tasks "
        f"WHERE {_tag_match_noprefix} AND status='queued'{ph_guard} "
        f"AND {_session_serial_guard_sql('agent_tasks', 'a2')} "
        f"ORDER BY created_at ASC LIMIT {int(limit)}"
    ), params
def _claim_repo_key_expr(alias: str = "t") -> str:
    from src.kernel.session_manager import _is_mysql_backend
    return f"{alias}.repo_key" if _is_mysql_backend() else f"LOWER({alias}.repo_key)"


def _claim_repo_set(owner_id: str, repos: tuple = ()) -> list:
    from src.kernel.repo_key import from_repo_key

    out: list = []
    for _raw in (owner_id, *(repos or ())):
        _bare = from_repo_key(str(_raw or "").strip()) or str(_raw or "").strip()
        if _bare and _bare not in out:
            out.append(_bare)
    return out


def _claim_repo_match(repos) -> tuple:
    from src.kernel.repo_key import repo_key_candidates, repo_key_claim_fold

    cands: list[str] = []
    for _bare in repos or ():
        for _c in (repo_key_candidates(_bare) or [_bare]):
            _folded = repo_key_claim_fold(_c)
            if _folded and _folded not in cands:
                cands.append(_folded)
    if not cands:
        return "NULL", ()
    return ",".join(["?"] * len(cands)), tuple(cands)


def _claim_candidates_fifo(cursor, tag: str, scope: str, owner_id: str, owner_name: str,
                           ph_guard_t: str, limit: int, uid_hint: int = 0,
                           extra_where: str = "",
                           repos: tuple = ()) -> list:
    _tag_match = ("(t.pool_tag!='' AND COALESCE(t.runtime_id,0)=0)" if tag == "all"
                  else "(t.pool_tag=? AND COALESCE(t.runtime_id,0)=0)")
    params: list = [] if tag == "all" else [tag]
    where = f"{_tag_match} AND t.status='queued'{ph_guard_t}{extra_where or ''}"
    if scope == "repo":
        _match_ph, _match_args = _claim_repo_match(_claim_repo_set(owner_id, repos))
        params.extend(_match_args)
        where += f" AND {_claim_repo_key_expr('t')} IN ({_match_ph})"
    elif scope == "user":
        uid = str(uid_hint or "").strip()
        if not uid or uid == "0":
            from src.domains.mgmt import public as _mgmt_public_uid
            uid = str(_mgmt_public_uid.account_id_by_username_ci_any(
                owner_name, cursor=cursor) or "")
        params.append(uid)
        where += (" AND t.user_id=?"
                  " AND (COALESCE(t.pool_engine_ids,'') NOT IN ('', '[]')"
                  " OR COALESCE(t.pool_engine_uids,'') NOT IN ('', '[]'))")
    from src.domains.runtime.engine import sandbox_queue as _sq_park
    _pk_sql, _pk_param = _sq_park.claim_park_filter(cursor, alias="t")
    where += _pk_sql
    _where_params = tuple(params) + tuple(_pk_param)
    active_issue, active_agent = _active_session_snapshot(cursor)
    return _paged_active_candidates(
        cursor, "SELECT t.id, t.issue_session_id, t.agent_session_id FROM agent_tasks t",
        where, _where_params, "t.created_at ASC, t.id ASC",
        active_issue, active_agent, limit, "claim_by_tag")


def _prefetch_placeholder_stages(candidate_ids, allow_queue: bool) -> None:
    if not allow_queue or not candidate_ids:
        return
    try:
        from src.domains.runtime.engine.takeover_window import PLACEHOLDER_EVENT_TYPE
        _marks = ",".join("?" for _ in candidate_ids)
        keys: list = []
        with _rt_read_ctx() as c:
            c.execute(
                f"SELECT repo_key, issue_id FROM agent_tasks WHERE id IN ({_marks}) AND event_type=?",
                tuple(candidate_ids) + (PLACEHOLDER_EVENT_TYPE,))
            for _rk, _iid in (c.fetchall() or []):
                k = (str(_rk or ""), str(_iid or ""))
                if k[0] and k[1] and k not in keys:
                    keys.append(k)
        for k in keys[:_PLACEHOLDER_STAGE_PREFETCH_MAX]:
            _current_stage_for_claim(k[0], k[1], allow_remote=True)
    except Exception as _pe:
        log.debug(f"claim_by_tag: placeholder stage prefetch skipped: {_pe}")


def _claim_by_tag_plan(tag: str, runtime_id: int, allow_queue: bool, expected_task_id):
    with _rt_read_ctx() as c:
        c.execute(
            "SELECT ec.tag, rc.scope, rc.owner_id, rc.owner_name, COALESCE(rc.id,0) "
            "FROM engine_capabilities ec "
            "JOIN agent_runtimes ar ON ar.id = ec.runtime_id "
            "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
            "WHERE ec.runtime_id=? AND ec.enabled=1 AND (ec.tag=? OR ec.tag='all')",
            (runtime_id, tag))
        row = c.fetchone()
        _broadcast_enabled = _runtime_broadcast_enabled(c, runtime_id)
        _half_open_probe = False
        if row:
            try:
                from src.domains.runtime.engine.claim_gate import (
                    _runtime_probe_state, half_open_probe_pending)
                _half_open_probe = half_open_probe_pending(
                    _runtime_probe_state(c, runtime_id))
            except Exception as _pe:
                log.debug(f"claim_by_tag: half-open probe check skipped for {runtime_id}: {_pe}")
    if not row:
        return None
    scope = row[1] or "global"
    owner_id = row[2] or ""
    owner_name = row[3] or ""
    _repos: list = []
    if scope == "repo":
        _cred_id = int(row[4] or 0) if len(row) > 4 else 0
        if _cred_id:
            try:
                from src.domains.runtime.public import credential_repo_keys as _crk_plan
                _repos = list(_crk_plan(_cred_id) or [])
            except Exception as _rke:
                log.debug(f"claim_by_tag: repo set resolve failed cid={_cred_id}: {_rke}")
                _repos = []
    _uid = ""
    if scope == "user":
        try:
            from src.domains.mgmt import public as _mgmt_public_uid
            with _rt_read_ctx() as _uc:
                _uid = str(_mgmt_public_uid.account_id_by_username_ci_any(
                    owner_name, cursor=_uc) or "")
        except Exception as _ue:
            log.debug(f"claim_by_tag: user scope uid resolve failed: {_ue}")
            _uid = ""
    _cols_cached = _table_columns_if_cached("agent_tasks")
    if _cols_cached is not None:
        _has_event_type = "event_type" in _cols_cached
    else:
        with db_lock:
            _task_cols = _table_columns("agent_tasks")
        _has_event_type = "event_type" in _task_cols
    _explicit_only = not _broadcast_enabled
    plan = {"scope": scope, "owner_id": owner_id, "owner_name": owner_name, "uid": _uid,
            "repos": tuple(_repos), "has_event_type": _has_event_type, "candidates": None,
            "half_open_probe": bool(_half_open_probe)}
    if expected_task_id is not None:
        return plan
    from src.domains.runtime.engine.takeover_window import PLACEHOLDER_EVENT_TYPE as _PET
    _ph = "" if (allow_queue or not plan["has_event_type"]) else (
        f" AND COALESCE(t.event_type,'') <> '{_PET}'")
    with _rt_read_ctx() as c:
        plan["candidates"] = _claim_candidates_fifo(
            c, tag, scope, owner_id, owner_name, _ph, _CLAIM_CANDIDATE_LIMIT, uid_hint=_uid,
            repos=plan["repos"],
            extra_where=(" AND COALESCE(t.pool_engine_ids,'') NOT IN ('', '[]')"
                         if _explicit_only else ""))
    _prefetch_placeholder_stages(plan["candidates"], allow_queue)
    return plan


def _takeover_placeholder_gate(cursor, task_id: str, allow_queue: bool) -> tuple[bool, str]:
    if not allow_queue:
        return True, ""
    row = _takeover_placeholder_row(cursor, task_id)
    if not row:
        return True, ""
    from src.domains.runtime.engine.takeover_window import placeholder_claimable
    stage = _current_stage_for_claim(row.get("repo_key") or "", row.get("issue_id") or "",
                                      allow_remote=False)
    ok, why = placeholder_claimable(
        row, allow_queue=True, current_stage=stage, cancel_expired=False)
    if not ok and why == "window_passed":
        from src.domains.runtime.engine.takeover_window import (
            WINDOW_PASSED_REASON, cancel_placeholder_with_cursor,
        )
        try:
            cancel_placeholder_with_cursor(cursor, task_id, WINDOW_PASSED_REASON)
            _rt_db.commit()
        except Exception as _ce:
            log.warning(f"claim_by_tag: cancel expired placeholder {task_id} failed: {_ce}")
            try:
                _rt_db.rollback()
            except Exception as _swallow_e:
                log.warning(f"_takeover_placeholder_gate: swallowed exception: {_swallow_e}")
                _record_swallowed("service._takeover_placeholder_gate")
    return ok, why


def _claim_env_float(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name, "") or default))
    except (TypeError, ValueError):
        return default


_CLAIM_HEALTH_TTL = _claim_env_float("CLAIM_HEALTH_TTL", 30.0)
_CLAIM_HEALTH_CACHE_MAX = max(1, int(_claim_env_float("CLAIM_HEALTH_CACHE_MAX", 4096)))
_CLAIM_HEALTH_CACHE: dict[int, tuple[float, bool]] = {}
_CLAIM_HEALTH_CACHE_LOCK = threading.Lock()


def _runtime_upgrading_block_reason(cursor, runtime_id: int) -> str:
    from src.domains.runtime.engine.health import (
        is_upgrading_status as _is_upgrading_status,
        upgrading_claim_block_reason as _upgrading_block_reason,
    )
    row = None
    try:
        row = cursor.execute(
            "SELECT COALESCE(status,''), last_seen_at, COALESCE(credential_id,0) "
            "FROM agent_runtimes WHERE id=?",
            (runtime_id,)).fetchone()
        _compat_fallback = False
    except DB_ERRORS as _e:
        if not _is_missing_column_error(_e):
            log.warning(f"_runtime_upgrading_block_reason: DB error for "
                        f"runtime={runtime_id}: {_e}, conservatively reject claim")
            return "runtime_read_error"
        # Old schema without last_seen_at: keep upgrading blocked, let the
        # claim gate handle online/offline health with its own compat read.
        _compat_fallback = True
    if _compat_fallback:
        try:
            row = cursor.execute(
                "SELECT COALESCE(status,''), COALESCE(credential_id,0) "
                "FROM agent_runtimes WHERE id=?",
                (runtime_id,)).fetchone()
        except DB_ERRORS as _e:
            log.warning(f"_runtime_upgrading_block_reason: compat read failed for "
                        f"runtime={runtime_id}: {_e}, conservatively reject claim")
            return "runtime_read_error"
        if not row:
            return ""
        if _is_upgrading_status(row[0]):
            return "upgrading"
        return ""
    if not row:
        return ""
    if not (row[2] or 0):
        return "upgrading" if _is_upgrading_status(row[0]) else ""
    return _upgrading_block_reason(row[0], row[1],
                                   stale_seconds=_RUNTIME_STALE_SECONDS)


def _runtime_upgrading(cursor, runtime_id: int) -> bool:
    return bool(_runtime_upgrading_block_reason(cursor, runtime_id))


def _claim_engine_healthy(runtime_id: int) -> bool:
    if not runtime_id:
        return True
    _now = time.monotonic()
    if _CLAIM_HEALTH_TTL > 0:
        with _CLAIM_HEALTH_CACHE_LOCK:
            _hit = _CLAIM_HEALTH_CACHE.get(runtime_id)
        if _hit and (_now - _hit[0]) < _CLAIM_HEALTH_TTL:
            return _hit[1]
    try:
        from src.domains.runtime.engine.health_scorer import is_healthy as _is_healthy
        _ok = bool(_is_healthy(runtime_id, force_refresh=True))
    except Exception as _he:
        log.warning(f"claim_by_tag: health check failed for engine {runtime_id}: {_he}, reject this round")
        return False
    if _CLAIM_HEALTH_TTL > 0:
        with _CLAIM_HEALTH_CACHE_LOCK:
            if len(_CLAIM_HEALTH_CACHE) >= _CLAIM_HEALTH_CACHE_MAX:
                _CLAIM_HEALTH_CACHE.clear()
            _CLAIM_HEALTH_CACHE[runtime_id] = (_now, _ok)
    return _ok


def _claim_by_tag_impl(tag: str, runtime_id: int, expected_task_id=None, expected_event_seq=None,
                 allow_queue: bool = False, _llm_blocked=None) -> dict | None:
    from src.kernel.lock_instrument import lock_owner
    from src.domains.runtime.engine.takeover_window import PLACEHOLDER_EVENT_TYPE

    _plan = _claim_by_tag_plan(tag, runtime_id, allow_queue, expected_task_id)
    if _plan is None:
        return None
    scope = _plan["scope"]
    owner_id = _plan["owner_id"]
    owner_name = _plan["owner_name"]
    _has_event_type = _plan["has_event_type"]
    _candidate_ids = _plan["candidates"]
    _ph_guard_t = "" if (allow_queue or not _has_event_type) else (
        f" AND COALESCE(t.event_type,'') <> '{PLACEHOLDER_EVENT_TYPE}'")
    _ph_guard = "" if (allow_queue or not _has_event_type) else (
        f" AND COALESCE(event_type,'') <> '{PLACEHOLDER_EVENT_TYPE}'")

    if expected_task_id is None and not _candidate_ids:
        return None
    _claim_priv_preflight = _claim_private_repo_preflight(
        runtime_id,
        [expected_task_id] if expected_task_id is not None else _candidate_ids)

    if not _claim_engine_healthy(runtime_id) and not _plan.get("half_open_probe"):
        try:
            from src.domains.runtime.engine.instances import runtime_instance_name as _rin_h
            _eng_disp = _rin_h(runtime_id)
        except Exception:
            _eng_disp = runtime_id
        log.info(f"claim_by_tag: engine {runtime_id}({_eng_disp}) unhealthy "
                 f"(low score/consecutive failures), skip claiming")
        return None

    try:
        from src.domains.runtime.engine.engine_select import (
            engine_capability_tags as _ect, is_agent_role as _is_role)
    except Exception as _gie:
        log.warning(f"claim_by_tag: role guard import failed, fail-closed: {_gie}")
        return None
    try:
        _engine_roles: list = _ect(runtime_id) or []
    except Exception as _ere:
        log.warning(f"claim_by_tag: capability tags lookup failed for engine {runtime_id}: {_ere}")
        _engine_roles = []

    with lock_owner("claim_by_tag"), db_lock:
        c = _rt_db.cursor()
        try:
            if _runtime_upgrading_block_reason(c, runtime_id):
                return None
            from src.domains.runtime.engine.claim_gate import engine_claim_block
            _egate = engine_claim_block(c, runtime_id, check_capacity=False)
            if not _egate.allowed:
                try:
                    from src.kernel.claim_metrics import record_rejected as _rec_rej
                    _rec_rej(runtime_id, _egate.reason)
                except Exception as _me:
                    log.debug(f"claim gate: reject metric failed for {runtime_id}: {_me}")
                _log_claim_reject_throttled(
                    runtime_id, _egate.reason,
                    detail=(f", {_egate.detail}" if _egate.detail else ""))
                return None
            _probe_status = ""
            _cred_id, _max_concurrent = 0, None
            try:
                _pv = c.execute(
                    "SELECT COALESCE(probe_status,''), COALESCE(credential_id,0), "
                    "max_concurrent FROM agent_runtimes WHERE id=?",
                    (runtime_id,)).fetchone()
            except Exception:
                _pv = None
            if _pv:
                _probe_status = _pv[0] or ""
                _cred_id = int(_pv[1] or 0)
                _max_concurrent = _pv[2]
            try:
                _note_claim_gate_open(runtime_id, _probe_status)
            except Exception:
                pass

            if _max_concurrent is None:
                _mc_row = c.execute(
                    "SELECT max_concurrent FROM agent_runtimes WHERE id=?",
                    (runtime_id,)).fetchone()
                _max_concurrent = _mc_row[0] if _mc_row else None
            _active_before = _real_active_count(c, runtime_id)
            if _max_concurrent and _active_before >= int(_max_concurrent):
                return None  # 引擎已满载（真实 active >= max_concurrent）
            # worker（凭据）级总并发闸。引擎还有空槽，但同凭据下全部
            # 引擎合计已到 worker 上限 → 本轮不认领（worker_saturated），任务留队列。
            if _worker_saturated(c, _cred_id):
                return None

            # provider 容量闸（云沙箱引擎，与 claim 同口径）。容量满 →
            # 本轮不认领，任务停留 queued 且 runtime_id 保持 0，由池内其它引擎认领；
            # 拒绝原因并进 claim_metrics（reason=sandbox_capacity）+ 每窗口 1 条 WARNING。
            if _claim_capacity_gate(c, runtime_id):
                _rt_db.commit()
                return None
            _candidate_ids = _plan["candidates"]
            if expected_task_id is not None:
                sql, params = _claim_candidate_sql(
                    tag, scope, owner_id, owner_name, c, _ph_guard_t, _ph_guard, 1,
                    uid_hint=_plan.get("uid") or 0, repos=_plan.get("repos") or ())
                c.execute(
                    sql.replace(" ORDER BY", " AND id=? AND event_seq=? ORDER BY"),
                    tuple(list(params) + [expected_task_id, expected_event_seq]))
                task_row = c.fetchone()
                if not task_row:
                    return None
                task_id = task_row[0]
                if not _private_repo_claim_allows(task_id, _claim_priv_preflight):
                    return None
                c.execute("SELECT pool_engine_ids FROM agent_tasks WHERE id=?", (task_id,))
                _pe_row = c.fetchone()
                if _pe_row and _pe_row[0]:
                    try:
                        _allowed = json.loads(_pe_row[0])
                        if _allowed and runtime_id not in _allowed:
                            if _pool_filter_allows_uid(c, task_id, runtime_id):
                                _allowed = None
                        if _allowed and runtime_id not in _allowed:
                            return None
                    except Exception as _swallow_e:
                        log.warning(f"claim_by_tag: swallowed exception: {_swallow_e}")
                        _record_swallowed("service.claim_by_tag")
                _candidate_ids = [task_id]
            elif not _candidate_ids:
                return None

            _is_bound = expected_task_id is not None
            claimed = False
            _evt_seq = None
            for task_id in _candidate_ids[:_CLAIM_CANDIDATE_LIMIT]:
                _skip = False
                if not _private_repo_claim_allows(task_id, _claim_priv_preflight):
                    if _is_bound:
                        return None
                    _skip = True
                if _is_bound:
                    _bt_row = c.execute("SELECT pool_tag FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
                    _bt_tag = (_bt_row[0] or "").strip().lower() if _bt_row else ""
                    if (_is_role(_bt_tag) and _bt_tag not in _engine_roles
                            and "all" not in _engine_roles):
                        log.warning(f"claim_by_tag: engine {runtime_id} caps={_engine_roles} "
                                    f"mismatch task {task_id} pool_tag={_bt_tag} (Issue #658/#3396), reject bound claim")
                        return None
                    if _selector_guard_blocks(c, task_id, runtime_id):
                        return None
                    _ph_ok, _ph_why = _takeover_placeholder_gate(c, task_id, allow_queue)
                    if not _ph_ok:
                        log.info(f"claim_by_tag: bound placeholder {task_id} not claimable "
                                 f"({_ph_why}), reject")
                        return None
                    if _disk_guard_blocks(c, task_id, runtime_id):
                        return None
                try:
                    from src.domains.runtime.engine.claim_cloud_gate import (
                        cloud_claim_snapshot as _ccs2, cloud_skip_reason as _csr2)
                    _csnap2 = _ccs2(c, runtime_id)
                    if _csnap2:
                        _crow2 = _claim_review_rows(c, [task_id]).get(str(task_id)) or {}
                        _creason2 = _csr2(_csnap2, _crow2)
                        if _creason2:
                            _note_cloud_skip(task_id, runtime_id, _creason2, {"cloud": _csnap2})
                            if _creason2 == "cloud_llm_unavailable" and _llm_blocked is not None:
                                _llm_blocked.append((str(task_id), _csnap2))
                            continue
                except Exception as _cge2:
                    log.debug(f"claim_by_tag cloud gate skipped: {_cge2}")
                if not _is_bound:
                    c.execute("SELECT pool_engine_ids, pool_tag FROM agent_tasks WHERE id=?", (task_id,))
                    _pe_row = c.fetchone()
                    _task_pool_tag = ""
                    if _pe_row:
                        _task_pool_tag = (_pe_row[1] or "").strip().lower()
                    if (_is_role(_task_pool_tag) and _task_pool_tag not in _engine_roles
                            and "all" not in _engine_roles):
                        log.info(f"claim_by_tag: engine {runtime_id} caps={_engine_roles} mismatch "
                                 f"task {task_id} pool_tag={_task_pool_tag} (Issue #658/#3396), skip")
                        _skip = True
                    if not _skip:
                        from src.domains.runtime.engine.claim_gate import task_claim_block
                        _tblock = task_claim_block(c, runtime_id, task_id,
                                                   allow_broadcast=True,
                                                   check_route=False,
                                                   check_pool=False)
                        if not _tblock.allowed:
                            log.info(f"claim_by_tag: task {task_id} not claimable "
                                     f"({_tblock.reason}), skip")
                            _skip = True
                    if _pe_row and _pe_row[0]:
                        import json as _json
                        try:
                            _allowed = _json.loads(_pe_row[0])
                            if _allowed and runtime_id not in _allowed:
                                if _pool_filter_allows_uid(c, task_id, runtime_id):
                                    _allowed = None
                            if _allowed and runtime_id not in _allowed:
                                _task_tag = ""
                                _task_repo = ""
                                _task_uid = 0
                                try:
                                    c.execute("SELECT pool_tag, repo_key, user_id FROM agent_tasks WHERE id=?", (task_id,))
                                    _trow = c.fetchone()
                                    if _trow:
                                        _task_tag = _trow[0] or ""
                                        _task_repo = _trow[1] or ""
                                        _task_uid = _trow[2] or 0
                                except Exception:
                                    pass
                                _log_pool_skip_once(task_id, runtime_id, _allowed)
                                _skip = True
                        except Exception as _swallow_e:
                            log.warning(f"claim_by_tag: swallowed exception: {_swallow_e}")
                            _record_swallowed("service.claim_by_tag")
                    if not _skip:
                        _ph_ok, _ph_why = _takeover_placeholder_gate(c, task_id, allow_queue)
                        if not _ph_ok:
                            log.info(f"claim_by_tag: placeholder {task_id} not claimable "
                                     f"({_ph_why}), skip")
                            _skip = True
                    if not _skip:
                        _prio_skip, _prio_log = _claim_priority_gate(c, task_id, runtime_id)
                        if _prio_log:
                            log.info(_prio_log)
                        if _prio_skip:
                            _skip = True
                if _skip:
                    continue

                _holder = _session_serial_holder(c, task_id)
                if _holder is None or _holder:
                    log.debug(f"claim_by_tag: task {task_id} blocked by same-session "
                              f"holder {_holder}, skip")
                    continue

                _qbc_sql, _qbc_param = _queued_baseline_clear_fragment()
                from src.domains.runtime.engine.sandbox_queue import claim_park_filter as _cpf
                _qpk_sql, _qpk_param = _cpf(c, alias="", now_iso="")
                c.execute(
                    "UPDATE agent_tasks SET status='running', runtime_id=?, started_at=?"
                    + _qbc_sql + " WHERE id=? AND status='queued'" + _qpk_sql,
                    (runtime_id, datetime.now(timezone.utc).isoformat()) + _qbc_param
                    + (task_id,) + tuple(_qpk_param)
                )
                claimed = c.rowcount > 0
                if claimed:
                    try:
                        from src.domains.runtime.engine import backend_health as _bh_half
                        _bh_half.note_claim_started(c, runtime_id)
                    except Exception as _bhe:
                        log.debug(f"claim_by_tag: half-open mark failed for {runtime_id}: {_bhe}")
                    try:
                        c.execute("UPDATE agent_runtimes SET busy_slots=? WHERE id=?",
                                  (_active_before + 1, runtime_id))
                    except Exception as _bs_e:
                        log.debug(f"claim_by_tag: busy snapshot refresh failed for {runtime_id}: {_bs_e}")
                    try:
                        c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
                        _evt_seq = c.fetchone()
                    except Exception as _ee:
                        log.warning(f"claim_by_tag: sync event running failed for task {task_id}: {_ee}")
                    break
            _rt_db.commit()
        except Exception as e:
            log.warning(f"claim_by_tag failed: {e}")
            _rt_db.rollback()
            return None
    if not claimed:
        return None

    _ev = locals().get("_evt_seq")
    if _ev and _ev[0]:
        try:
            _rt_db.cursor().execute(
                "UPDATE events SET status='running', completed_at='' "
                "WHERE seq=? AND status IN ('pending','running')",
                (_ev[0],))
            _rt_db.commit()
        except Exception as _ee:
            log.warning(f"claim_by_tag: sync event running failed for task {task_id}: {_ee}")
            try:
                _rt_db.rollback()
            except Exception as _swallow_e:
                log.warning(f"claim_by_tag: swallowed exception: {_swallow_e}")
                _record_swallowed("service.claim_by_tag")
        try:
            from src.domains.runtime.event_store import record_dispatch_receipt
            from src.domains.runtime.pipeline.dispatch_closure import (
                RECEIPT_PICKED, RECEIPT_STARTED)
            record_dispatch_receipt(_ev[0], [RECEIPT_PICKED, RECEIPT_STARTED])
        except Exception as _re:
            log.warning(f"claim_by_tag: dispatch receipt failed seq={_ev[0]}: {_re}")
    task = _backfill_claim_event_type(get_task(task_id), "claim_by_tag")
    if task:
        task["status"] = "running"
        try:
            _isid = task.get("issue_session_id") or ""
            _sid = task.get("runtime_session_id") or ""
            if _isid and _sid:
                _eng_name = ""
                with db_lock:
                    c.execute("SELECT name FROM agent_runtimes WHERE id=?", (runtime_id,))
                    _er = c.fetchone()
                    _eng_name = (_er[0] or "") if _er else ""
                with db_lock:
                    c.execute("SELECT session_engine FROM issue_agent_session WHERE id=?", (_isid,))
                    _sr = c.fetchone()
                _ptr_engine = (_sr[0] or "") if _sr else ""
                if _eng_name and _ptr_engine and _ptr_engine != _eng_name:
                    task["runtime_session_id"] = ""
                    _warned = False
                    try:
                        from src.domains.runtime.engine import backend_health as _bh_cross
                        _warned = _bh_cross.note_cross_engine(
                            task_id, runtime_id, _eng_name, _ptr_engine)
                    except Exception as _bhe:
                        log.debug(f"claim_by_tag: cross-engine metric failed: {_bhe}")
                    if not _warned:
                        log.info(f"claim_by_tag: drop cross-engine session pointer "
                                 f"(ptr={_ptr_engine} engine={_eng_name} task={task_id})")
        except Exception as e:
            log.warning(f"claim_by_tag session engine guard failed: {e}")
        if task.get("event_seq"):
            try:
                from src.domains.runtime.engine.instances import runtime_instance_name as _rin
                with db_lock:
                    c = _rt_db.cursor()
                    c.execute("UPDATE events SET runtime=? WHERE seq=?", (_rin(runtime_id), task["event_seq"]))
                    _rt_db.commit()
            except Exception as _swallow_e:
                log.warning(f"claim_by_tag: swallowed exception: {_swallow_e}")
                _record_swallowed("service.claim_by_tag")
    from src.domains.runtime.engine.instances import runtime_instance_name
    log.info(f"claim_by_tag: tag={tag} runtime={runtime_id}({runtime_instance_name(runtime_id)}) task={task_id}")
    if task and not (task.get("repo_gitcode_token") or ""):
        try:
            task["repo_gitcode_token"] = _get_task_token(task)
        except Exception as _te:
            log.warning(f"claim_by_tag: inject token failed for task {task_id}: {_te}")
    return task


_BUSY_SLOT_DECREMENT_SQL = (
    "UPDATE agent_runtimes SET busy_slots = "
    "CASE WHEN busy_slots > 0 THEN busy_slots - 1 ELSE 0 END WHERE id=?"
)




def claim_by_tag(tag: str, runtime_id: int, expected_task_id=None,
                 expected_event_seq=None, allow_queue: bool = False) -> dict | None:
    _blocked: list = []
    out = _claim_by_tag_impl(tag, runtime_id, expected_task_id,
                             expected_event_seq, allow_queue, _llm_blocked=_blocked)
    if _blocked:
        try:
            from src.domains.runtime import public as _rt_public
            for _tid, _snap in _blocked:
                _rt_public.mark_task_llm_blocked(
                    str(_tid),
                    reason=str(((_snap.get("llm_reasons") or {}).get(str(_tid)))
                               or "no_user_credential"),
                    message="该任务没有可用 LLM 凭据：未被领取，配置后自动恢复",
                    hint="在用户/仓库/系统 LLM 凭据区配置对应 engine 或 common 凭据",
                    source="",
                    engine_type=str(_snap.get("engine_type") or ""),
                    mode=str(_snap.get("mode") or "user"))
        except Exception as _be:
            log.warning(f"claim_by_tag: llm blocked marker failed: {_be}")
    return out

def _real_active_count(cursor, runtime_id: int) -> int:
    _slot_ph = ",".join("?" for _ in _SLOT_OCCUPYING_STATUSES)
    cursor.execute(
        "SELECT COUNT(*) FROM agent_tasks "
        f"WHERE runtime_id=? AND status IN ({_slot_ph})",
        (runtime_id,) + _SLOT_OCCUPYING_STATUSES)
    r = cursor.fetchone()
    return r[0] if r else 0


def _worker_saturated(cursor, credential_id: int) -> bool:
    """worker（凭据）总并发是否已达上限（认领链闸门，Issue #6734）。

    规则唯一真源在 ``worker_capacity.worker_verdict``（与派发判定同尺子）：
    0/空=不限额；>=1 时按该凭据下全部引擎 active 合计判定。缺列/行缺失→放行，
    上限已配置但计数不可读→按满载拒绝。Lock contract：调用方已持有 db_lock。
    """
    _v = _worker_verdict(cursor, credential_id)
    return bool(_v and _v.get("blocked"))


def refresh_busy_snapshot(runtime_id: int, cursor=None):
    if not runtime_id:
        return
    if cursor is not None:
        _n = _real_active_count(cursor, runtime_id)
        cursor.execute("UPDATE agent_runtimes SET busy_slots=? WHERE id=?", (_n, runtime_id))
        return
    from src.kernel.session_manager import db as _db, db_lock as _dl
    with _dl:
        _n = _real_active_count(_rt_db.cursor(), runtime_id)
        _rt_db.cursor().execute("UPDATE agent_runtimes SET busy_slots=? WHERE id=?", (_n, runtime_id))
        _rt_db.commit()


def release_busy_slot(runtime_id, cursor=None):
    if not runtime_id:
        return
    if cursor is not None:
        cursor.execute(_BUSY_SLOT_DECREMENT_SQL, (runtime_id,))
        return
    from src.kernel.session_manager import db as _db, db_lock as _dl
    with _dl:
        _rt_db.cursor().execute(_BUSY_SLOT_DECREMENT_SQL, (runtime_id,))
        _rt_db.commit()


TIMEOUT_SOURCE_MARKER = "PENDING_SELF_REPORT_TIMEOUT"

TASK_ACTIVITY_GUARD_SECONDS = int(os.environ.get("TASK_ACTIVITY_GUARD_SECONDS", "600"))

TIMEOUT_REVIVE_WINDOW_SECONDS = int(os.environ.get("TIMEOUT_REVIVE_WINDOW_SECONDS", "1800"))


def _epoch_of(value) -> float | None:
    if not value:
        return None
    try:
        from src.domains.runtime.engine.health import parse_dt
        _v = parse_dt(value)
        return float(_v) if _v is not None else None
    except Exception:
        return None


def task_last_activity(task_id) -> float | None:
    try:
        with db_lock:
            c = _rt_db.cursor()
            rows = c.execute(
                "SELECT created_at FROM task_messages WHERE task_id=? ORDER BY id DESC LIMIT 20",
                (task_id,)
            ).fetchall()
        _best = None
        for (_ts,) in rows or []:
            _e = _epoch_of(_ts)
            if _e is not None and (_best is None or _e > _best):
                _best = _e
        return _best
    except Exception as e:
        log.warning(f"task_last_activity failed for task {task_id}: {e}")
        return None


def task_recently_active(task_id, window_seconds: int | None = None) -> bool:
    _win = TASK_ACTIVITY_GUARD_SECONDS if window_seconds is None else int(window_seconds)
    _ts = task_last_activity(task_id)
    if _ts is None:
        return False
    return _ts >= datetime.now(timezone.utc).timestamp() - _win


def validate_run_token(task: dict | None, run_token: str = "") -> str:
    if not task or not run_token:
        return "ok"
    _st = task.get("status")
    if _st in TASK_TERMINAL_STATUSES:
        return "noop"
    if task.get("started_at") != run_token:
        return "stale"
    if _st not in ("running", "dispatched", TASK_PENDING_SELF_REPORT):
        return "stale"
    return "ok"


_TERMINAL_STATUSES = ("completed", "failed", "cancelled")


def _cascade_real_result(cursor, event_seq: int, task_result_text: str = None,
                         task_id: str = "") -> str:
    _cand = (task_result_text or "").strip()
    if not _cand:
        try:
            _sql = ("SELECT result_text FROM agent_tasks WHERE event_seq=? "
                    "AND result_text IS NOT NULL AND result_text!='' ")
            _params: tuple = (event_seq,)
            if task_id:
                _sql += "AND id=? "
                _params = (event_seq, task_id)
            _sql += "ORDER BY created_at DESC LIMIT 1"
            _assert_sql_arity(_sql, _params, context="agent_tasks result lookup",
                              event_seq=event_seq, columns=["result_text"])
            _row = cursor.execute(_sql, _params).fetchone()
            _cand = ((_row[0] if _row else "") or "").strip()
        except Exception as _e:
            log.warning(f"_cascade_real_result: lookup failed for seq={event_seq} task={task_id}: {_e}")
            return ""
    if not _cand and task_id:
        try:
            _cand = (_last_agent_message_text(cursor, task_id) or "").strip()
        except Exception as _e:
            log.debug(f"_cascade_real_result: message fallback failed for task={task_id}: {_e}")
            _cand = ""
    if not _cand or _cascade.is_cascade_result_text(_cand):
        return ""
    return _cand


def _last_agent_message_text(cursor, task_id: str, *, skip_post_error: bool = False,
                             limit: int = 1, max_len: int = 2000) -> str:
    _classify = None
    if skip_post_error:
        from src.domains.runtime.engine.result_validity import (
            classify_completion_write_error)
        _classify = classify_completion_write_error
    _base = ("SELECT content FROM task_messages WHERE task_id=? AND type='text' "
             "AND content IS NOT NULL AND content!='' ")
    _order = "ORDER BY seq DESC, id DESC LIMIT ?"
    _params = (task_id, max(1, int(limit)))

    def _pick(rows) -> str:
        for _row in (rows or []):
            _text = str((_row[0] if _row else "") or "").strip()
            if not _text:
                continue
            if _classify and _classify(_text):
                continue
            return _text[:max_len]
        return ""

    _actor_sql = (_base
                  + "AND (actor IS NULL OR actor='' OR lower(actor)='agent') "
                  + _order)
    try:
        _assert_sql_arity(_actor_sql, _params, context="task message fallback",
                          columns=["content"])
        _rows = cursor.execute(_actor_sql, _params).fetchall()
    except Exception:
        _rows = None
    if _rows is not None:
        return _pick(_rows)
    _fallback_sql = _base + _order
    try:
        _assert_sql_arity(_fallback_sql, _params, context="task message fallback",
                          columns=["content"])
        return _pick(cursor.execute(_fallback_sql, _params).fetchall())
    except Exception:
        return ""


_COMPLETION_CIRCUIT_KEYS = (
    "session_circuit_open", "session_circuit_until",
    "session_circuit_half_open", "session_last_error_code",
    "session_last_failure_at", "session_last_success_at",
    "credential_circuit_open", "credential_circuit_opened_at",
    "credential_circuit_closed_at")


def _attach_completion_circuit(post_error, runtime_id, *, task_id=""):
    rid = int(runtime_id or 0)
    if not rid or not isinstance(post_error, dict):
        return post_error
    try:
        from src.domains.runtime.engine import session_guard
        state = session_guard.session_state(rid)
        window = {}
        if post_error.get("credential_circuit"):
            window = session_guard.note_credential_circuit_open(rid) or {}
        merged = dict(post_error)
        circuit = {k: state.get(k) for k in _COMPLETION_CIRCUIT_KEYS
                   if state.get(k) not in (None, "", False)}
        if window:
            circuit.update(window)
            merged.update(window)
        if circuit:
            merged["session_circuit"] = circuit
        return merged
    except Exception as exc:
        log.debug(f"complete_task: circuit state lookup failed task={task_id}: {exc}")
        return post_error


def _recover_completion_write_error(result_text, *, runtime_id=0, task_id="",
                                    pre_output=None) -> dict:
    from src.domains.runtime.engine.result_validity import (
        classify_completion_write_error)
    post_error = classify_completion_write_error(result_text)
    if not post_error:
        return {"post_error": None, "result_text": result_text,
                "pre_output": pre_output, "preserved": False}
    post_error = _attach_completion_circuit(
        post_error, runtime_id, task_id=task_id or "")
    preserved = ""
    if not pre_output and task_id:
        try:
            with db_lock:
                preserved = _last_agent_message_text(
                    _rt_db.cursor(), task_id,
                    skip_post_error=True, limit=20, max_len=4000)
        except Exception as _pe_msg:  # noqa: BLE001
            preserved = ""
            log.debug(f"completion write error: preserved output lookup failed "
                      f"task={task_id}: {_pe_msg}")
        if preserved:
            result_text = preserved
            from src.domains.runtime.event_store import parse_agent_output_json
            pre_output = parse_agent_output_json(result_text)
    log.warning(f"Task {task_id}: completion write error "
                f"({post_error.get('error_code')}), result preserved from "
                f"task messages={bool(preserved)}")
    return {"post_error": post_error, "result_text": result_text,
            "pre_output": pre_output, "preserved": bool(preserved)}


def _merge_preserving_failure_info(base, extra):
    if not isinstance(extra, dict) or not extra:
        return base
    if not isinstance(base, dict):
        return dict(extra)
    merged = dict(base)
    for _k, _v in extra.items():
        if _k not in merged or merged.get(_k) in (None, "", [], {}):
            merged[_k] = _v
    return merged


def _completion_post_error_failure_info(post_error):
    from src.domains.runtime.engine.finish_reason_terms import (
        FINISH_COMPLETED_WITH_ERRORS)
    from src.domains.runtime.engine.result_validity import CODE_POST_UPSTREAM_ERROR
    info = {
        "finish_reason": FINISH_COMPLETED_WITH_ERRORS,
        "phase": "finish",
        "error_code": post_error.get("error_code") or CODE_POST_UPSTREAM_ERROR,
        "reason": post_error.get("reason") or "",
        "message": post_error.get("message") or "",
        "retryable": False,
    }
    for key in ("credential_circuit_open", "credential_circuit_opened_at",
                "credential_circuit_closed_at"):
        if key in post_error:
            info[key] = post_error[key]
    if isinstance(post_error.get("session_circuit"), dict):
        info.update(post_error["session_circuit"])
    return info


def _completion_post_error_error_entry(post_error, agent_type=""):
    from src.domains.runtime.engine.result_validity import CODE_POST_UPSTREAM_ERROR
    return {
        "error_code": post_error.get("error_code") or CODE_POST_UPSTREAM_ERROR,
        "message": post_error.get("message") or "",
        "reason": post_error.get("reason") or "",
        "agent_type": agent_type or "",
    }


_ORIGINAL_FAILURE_STATUSES = ("completed", "failed", "cancelled",
                              "timeout_failed", "blocked")


def _fetch_original_task_failure(cursor, event_seq: int, task_id: str = "") -> dict:
    _sql = ("SELECT id, errors, result_text, exit_code FROM agent_tasks "
            "WHERE id=? LIMIT 1")
    _params: tuple = (task_id,)
    if not task_id:
        _ph = ",".join("?" * len(_ORIGINAL_FAILURE_STATUSES))
        _sql = ("SELECT id, errors, result_text, exit_code FROM agent_tasks "
                f"WHERE event_seq=? AND status IN ({_ph}) "
                "ORDER BY created_at DESC LIMIT 1")
        _params = (event_seq, *_ORIGINAL_FAILURE_STATUSES)
    try:
        _assert_sql_arity(_sql, _params, context="agent_tasks original failure lookup",
                          event_seq=event_seq, columns=["errors", "result_text", "exit_code"])
        row = cursor.execute(_sql, _params).fetchone()
    except Exception as _e:
        log.warning(f"_fetch_original_task_failure: lookup failed for seq={event_seq} "
                    f"task={task_id}: {_e}")
        return {}
    if not row:
        return {}
    return {"id": str(row[0] or ""), "errors": row[1], "result_text": row[2] or "",
            "exit_code": row[3]}


_ACTIVE_CONTROLLER_STATUSES = ("queued", "dispatched", "running",
                               TASK_PENDING_SELF_REPORT, "takeover")


def _has_active_sibling_task(cursor, event_seq: int, task_id: str = "") -> bool:
    _ph = ",".join("?" * len(_ACTIVE_CONTROLLER_STATUSES))
    _sql = (f"SELECT 1 FROM agent_tasks WHERE event_seq=? "
            f"AND status IN ({_ph})")
    _params: list = [event_seq, *_ACTIVE_CONTROLLER_STATUSES]
    if task_id:
        _sql += " AND id<>?"
        _params.append(task_id)
    _sql += " LIMIT 1"
    try:
        _assert_sql_arity(_sql, _params, context="active controller lookup",
                          event_seq=event_seq)
        return cursor.execute(_sql, _params).fetchone() is not None
    except Exception as _e:
        log.warning(f"_has_active_sibling_task: lookup failed for seq={event_seq}: {_e}")
        return False


CASCADE_AUDIT_WINDOW_HOURS = 24
CASCADE_AUDIT_SCAN_LIMIT = 500

_SOURCELESS_ALERTED_SEQS: set = set()
_SOURCELESS_ALERTED_LOCK = threading.Lock()


def _sha_from_code_version(version: str) -> str:
    _parts = str(version or "").strip().rsplit("-", 2)
    if len(_parts) == 3 and _parts[0] == "g" and _parts[2]:
        return _parts[2]
    return ""


def _version_key(version: str) -> tuple:
    return tuple(int(p) for p in str(version or "").replace("-", ".").split(".")
                 if p.isdigit())


def _expected_code_version() -> str:
    _env = (os.environ.get("GRAPE_EXPECTED_CODE_VERSION") or "").strip()
    if _env:
        return _env
    try:
        from src.api.db_setup import get_min_code_version
        return str(get_min_code_version() or "").strip()
    except Exception:
        return ""


def build_deploy_state() -> dict:
    try:
        from src.api.code_version import current_code_version
        _ver = str(current_code_version() or "")
    except Exception:
        _ver = ""
    _expected = _expected_code_version()
    _ver_key = _version_key(_ver)
    _expected_key = _version_key(_expected)
    if not _ver_key or not _expected_key:
        _state = "build_unknown"
    elif _ver_key < _expected_key:
        _state = "deploy_lag"
    else:
        _state = "deployed"
    return {"state": _state, "version": _ver, "sha": _sha_from_code_version(_ver),
            "expected": _expected}


def _deploy_state_hint(deploy: dict) -> str:
    _state = (deploy or {}).get("state") or "build_unknown"
    if _state == "deploy_lag":
        return (f"build {deploy.get('version') or '?'} 落后于期望 "
                f"{deploy.get('expected') or '?'}：修复未部署")
    if _state == "deployed":
        return "当前构建与期望一致，收敛路径仍未覆盖"
    return "构建信息缺失（未暴露可映射 commit 的 sha），无法判定部署状态"


def audit_sourceless_cascade_compensations(window_hours: int = CASCADE_AUDIT_WINDOW_HOURS,
                                           limit: int = CASCADE_AUDIT_SCAN_LIMIT) -> dict:
    _hours = max(1, int(window_hours or CASCADE_AUDIT_WINDOW_HOURS))
    _cutoff = (datetime.now(timezone.utc) - timedelta(hours=_hours)).isoformat()
    _cols = _events_columns()
    _fi_col = "failure_info" if "failure_info" in _cols else "''"
    _statuses = _cascade.EVENT_TERMINAL_STATUSES
    _ph = ",".join("?" * len(_statuses))
    _rows = []
    try:
        with db_lock:
            _c = _rt_db.cursor()
            _rows = _c.execute(
                f"SELECT seq, result, {_fi_col}, cascade_reason, status FROM events "
                f"WHERE status IN ({_ph}) AND cascade_reason=? AND completed_at>=? "
                "ORDER BY seq DESC LIMIT ?",
                (*_statuses, _cascade.REASON_SYNTHESIZED, _cutoff,
                 max(1, int(limit)))).fetchall()
    except Exception as _e:
        log.warning(f"audit_sourceless_cascade_compensations: scan failed: {_e}")
        return {"scanned": 0, "sourceless": 0, "seqs": [], "new_seqs": [],
                "buckets": {"unattributed": 0, "lock_aborted": 0,
                            "deploy_lag": 0, "build_unknown": 0},
                "build": {"state": "build_unknown"}, "error": str(_e)}
    _seqs = []
    _lock_aborted: list = []
    try:
        from src.domains.runtime.agents.failure_info import parse_failure_info
    except Exception:
        parse_failure_info = None
    for _seq, _result, _fi_raw, _reason, _event_status in _rows or ():
        _info = (parse_failure_info(_fi_raw) if parse_failure_info else {}) or {}
        if _cascade.is_lock_aborted_compensation(result_text=_result or "",
                                                 failure_info=_info):
            _lock_aborted.append(int(_seq))
            continue
        if _cascade.is_sourceless_compensation(
                result_text=_result or "", cascade_reason=_reason or "",
                failure_info=_info, task_status=_event_status or ""):
            _seqs.append(int(_seq))
    _cascade_metrics.set_sourceless(len(_seqs))
    with _SOURCELESS_ALERTED_LOCK:
        _new_seqs = [s for s in _seqs if s not in _SOURCELESS_ALERTED_SEQS]
        _SOURCELESS_ALERTED_SEQS.clear()
        _SOURCELESS_ALERTED_SEQS.update(_seqs)
    _deploy = build_deploy_state()
    _state = _deploy.get("state") or "build_unknown"
    _unattributed = len(_seqs)
    _buckets = {
        "unattributed": _unattributed if _state == "deployed" else 0,
        "lock_aborted": len(_lock_aborted),
        "deploy_lag": _unattributed if _state == "deploy_lag" else 0,
        "build_unknown": _unattributed if _state == "build_unknown" else 0,
    }
    if _new_seqs:
        log.error(
            f"cascade release check: buckets unattributed={_buckets['unattributed']} "
            f"lock_aborted={_buckets['lock_aborted']} deploy_lag={_buckets['deploy_lag']} "
            f"build_unknown={_buckets['build_unknown']} in last {_hours}h "
            f"(issue #6669) | {_deploy_state_hint(_deploy)}; new_seqs={_new_seqs[:20]}")
    elif _lock_aborted:
        log.warning(
            f"cascade release check: {len(_lock_aborted)} lock-aborted compensation "
            f"terminal(s) in last {_hours}h carry cascade_converge attribution "
            f"(not unattributed); seqs={_lock_aborted[:20]}")
    return {"scanned": len(_rows or ()), "sourceless": len(_seqs),
            "seqs": _seqs, "new_seqs": _new_seqs,
            "buckets": _buckets, "build": _deploy}


def _cascade_event_terminal(cursor, event_seq: int, status: str, exit_code: int = None,
                            triggered_by: str = _cascade.TRIGGER_UPDATE_TASK_STATUS,
                            task_status: str = "", task_result_text: str = None,
                            task_id: str = "", failure_phase: str = "",
                            finish_reason: str = "", stalled=None,
                            failure_error_type: str = "",
                            failure_message: str = "",
                            ignore_backoff: bool = False):
    from src.kernel.lock_instrument import event_lock
    with event_lock(event_seq):
        return _cascade_event_terminal_impl(
            cursor, event_seq, status, exit_code=exit_code,
            triggered_by=triggered_by, task_status=task_status,
            task_result_text=task_result_text, task_id=task_id,
            failure_phase=failure_phase, finish_reason=finish_reason,
            failure_error_type=failure_error_type, failure_message=failure_message,
            stalled=stalled, ignore_backoff=ignore_backoff)


_EVENTS_CASCADE_COLUMNS = _cascade.CASCADE_FIELDS


def _invalidate_table_columns(table: str) -> None:
    _TABLE_COLS_CACHE.pop(table, None)


def _events_columns() -> set:
    try:
        return set(_table_columns("events") or ())
    except Exception as _e:
        log.warning(f"_cascade_event_terminal: events column probe failed: {_e}")
        return set()


def _is_missing_column_error(exc) -> bool:
    _t = str(exc or "").lower()
    return "1054" in _t or "unknown column" in _t or "no such column" in _t


_RAW_CURSOR_MODULES = ("pymysql.cursors",)
_DIALECT_GUARD_WARNED: set = set()
_CASCADE_FAIL_LOCK = threading.Lock()


def _as_terminal_cursor(cursor):
    try:
        if type(cursor).__module__ in _RAW_CURSOR_MODULES:
            from src.kernel import db_registry

            _kind = type(cursor).__name__
            _wrapped = db_registry._CompatCursor(cursor)
            with _CASCADE_FAIL_LOCK:
                _warn = _kind not in _DIALECT_GUARD_WARNED
                _DIALECT_GUARD_WARNED.add(_kind)
            _cascade_metrics.observe_raw_cursor(_kind)
            if _warn:
                log.warning(
                    f"_cascade_event_terminal: caller passed a raw pymysql cursor "
                    f"({_kind}) without the ?->%s dialect layer; it was wrapped in "
                    f"_CompatCursor at the terminal write point (Issue #4350). Fix the "
                    f"call site to pass a db_registry/_sweep_cursor cursor.")
            return _wrapped
    except Exception as _e:
        log.debug(f"_cascade_event_terminal: cursor dialect guard skipped: {_e}")
    return cursor


class _CascadeSkippedOutcome:

    __slots__ = ()

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "CASCADE_SKIPPED"


CASCADE_SKIPPED = _CascadeSkippedOutcome()

_CASCADE_FAIL_STATE: dict = {}
_CASCADE_FAIL_STATE_MAX = 256


def _cascade_backoff_seconds(name: str, default: str):
    try:
        return float(os.environ.get(name, default) or default)
    except (TypeError, ValueError):
        return float(default)


_CASCADE_BACKOFF_BASE = _cascade_backoff_seconds("CASCADE_FAIL_BACKOFF_BASE_SECONDS", "60")
_CASCADE_BACKOFF_MAX = _cascade_backoff_seconds("CASCADE_FAIL_BACKOFF_MAX_SECONDS", "1800")


def _cascade_backoff_delay(n: int) -> float:
    try:
        _exp = min(20, max(0, int(n) - 1))
        return min(_CASCADE_BACKOFF_MAX, _CASCADE_BACKOFF_BASE * (2 ** _exp))
    except Exception:
        return _CASCADE_BACKOFF_MAX


def _cascade_in_backoff(event_seq) -> bool:
    try:
        with _CASCADE_FAIL_LOCK:
            _st = _CASCADE_FAIL_STATE.get(int(event_seq))
            return bool(_st) and time.monotonic() < float(_st.get("next") or 0.0)
    except Exception:
        return False


def _cascade_note_failure(event_seq, task_status: str, reason: str, *,
                          lock: bool = False) -> tuple:
    try:
        with _CASCADE_FAIL_LOCK:
            if (int(event_seq) not in _CASCADE_FAIL_STATE
                    and len(_CASCADE_FAIL_STATE) >= _CASCADE_FAIL_STATE_MAX):
                try:
                    _CASCADE_FAIL_STATE.pop(next(iter(_CASCADE_FAIL_STATE)), None)
                except Exception:
                    _CASCADE_FAIL_STATE.clear()
            _st = _CASCADE_FAIL_STATE.setdefault(
                int(event_seq), {"n": 0, "next": 0.0, "reason": "", "status": "",
                                 "lock": False})
            _st["n"] = int(_st.get("n") or 0) + 1
            _delay = _cascade_backoff_delay(_st["n"])
            _st["next"] = time.monotonic() + _delay
            _changed = (_st.get("reason") != reason) or (_st.get("status") != task_status)
            _st["reason"] = reason
            _st["status"] = task_status
            _st["lock"] = bool(lock)
            return (bool(_changed or _st["n"] == 1), _st["n"], _delay)
    except Exception:
        return (True, 0, 0.0)


def _cascade_last_failure_is_lock(event_seq) -> bool:
    try:
        with _CASCADE_FAIL_LOCK:
            _st = _CASCADE_FAIL_STATE.get(int(event_seq))
            return bool(_st and _st.get("lock"))
    except Exception:
        return False


def _cascade_retry_decision(event_seq, attempt: int, lock_deadline: float,
                            attempts: int) -> tuple:
    if _cascade_last_failure_is_lock(event_seq):
        _now = time.monotonic()
        if not lock_deadline:
            lock_deadline = _now + _cascade.lock_retry_total_seconds()
        _delay = _cascade.lock_retry_delay(attempt)
        _retry = ((_now + _delay) < lock_deadline
                  and attempt < _cascade.lock_retry_attempts())
        return _retry, _delay, lock_deadline
    return attempt < attempts, _cascade.atomic_retry_delay(attempt), lock_deadline


def _cascade_retry_sleep(event_seq, attempt: int, delay: float, *, what: str) -> None:
    log.warning(f"{what}: seq={event_seq} cascade not converged (attempt {attempt}), "
                f"retry in {delay:.2f}s")
    if delay > 0:
        time.sleep(delay)


def _cascade_clear_failure(event_seq) -> None:
    try:
        with _CASCADE_FAIL_LOCK:
            _CASCADE_FAIL_STATE.pop(int(event_seq), None)
    except Exception:
        pass


def _reset_cascade_failure_backoff() -> None:
    with _CASCADE_FAIL_LOCK:
        _CASCADE_FAIL_STATE.clear()
        _DIALECT_GUARD_WARNED.clear()


def _event_needs_convergence(cursor, event_seq) -> bool:
    try:
        row = cursor.execute("SELECT status FROM events WHERE seq=?",
                             (event_seq,)).fetchone()
        if not row:
            return False
        return (row[0] or "") not in _TERMINAL_STATUSES
    except Exception:
        return True


def _write_cascade_failure_phase(cursor, event_seq, *, reason: str = "") -> bool:
    from src.domains.runtime.event_store import _events_column_exists
    if not _events_column_exists(cursor, "failure_info"):
        return False
    from src.domains.runtime.agents.failure_info import (
        build_failure_info, failure_info_json, parse_failure_info)
    row = cursor.execute("SELECT status, failure_info FROM events WHERE seq=?",
                         (event_seq,)).fetchone()
    if not row or (row[0] or "") in _TERMINAL_STATUSES:
        return True
    _prev = parse_failure_info(row[1])
    _info = build_failure_info(
        error_type="CascadeConvergeError",
        phase=_cascade.FAILURE_PHASE_CASCADE_CONVERGE,
        message=(reason or "task terminal committed but event terminal cascade failed"),
        exit_code=_prev.get("exit_code"),
        error_code=_cascade.ERROR_CODE_CASCADE_CONVERGE)
    for _key in ("finish_reason", "terminal", "stalled"):
        if _key in _prev:
            _info[_key] = _prev[_key]
    cursor.execute("UPDATE events SET failure_info=? WHERE seq=?",
                   (failure_info_json(_info), event_seq))
    return True


def _persist_cascade_failure_phase(cursor, event_seq, *, reason: str = "") -> bool:
    try:
        _ok = _write_cascade_failure_phase(cursor, event_seq, reason=reason)
    except Exception as _e:
        log.warning(f"_persist_cascade_failure_phase: failed for seq={event_seq}: {_e}")
        return False
    if not _ok:
        _cascade_metrics.observe_failed("unknown_column", stage="cascade_failure_phase")
        log.warning(f"_persist_cascade_failure_phase: no failure_info column for "
                    f"seq={event_seq}; attribution not persisted")
    return _ok

def _event_failure_attribution(cursor, event_seq) -> tuple[str, str]:
    """读事件既有 failure_info 的 (phase, error_code)；不可得返回空串（不阻断收敛）。

    Issue #8070：只捕获具体异常并记 warning（DB 错误 / 解析错误分开归类，不再静默吞）。
    """
    try:
        from src.domains.runtime.event_store import _events_column_exists
        if not _events_column_exists(cursor, "failure_info"):
            return "", ""
    except DB_ERRORS as _e:
        log.warning(f"_event_failure_attribution: column probe failed "
                    f"seq={event_seq}: {_e}")
        return "", ""
    try:
        from src.domains.runtime.agents.failure_info import parse_failure_info
        row = cursor.execute("SELECT failure_info FROM events WHERE seq=?",
                             (event_seq,)).fetchone()
        info = parse_failure_info(row[0] if row else None) or {}
    except DB_ERRORS as _e:
        log.warning(f"_event_failure_attribution: read failed seq={event_seq}: {_e}")
        return "", ""
    except (ImportError, TypeError, ValueError, AttributeError) as _e:
        log.warning(f"_event_failure_attribution: parse failed seq={event_seq}: {_e}")
        return "", ""
    return (str(info.get("phase") or ""), str(info.get("error_code") or ""))


def _event_failure_phase(cursor, event_seq) -> str:
    return _event_failure_attribution(cursor, event_seq)[0]
def _persist_cascade_failure_phase_with_retry(event_seq, *, reason: str = "") -> bool:
    _attempts = _cascade.atomic_retry_attempts()
    _last_error = None
    for _attempt in range(1, _attempts + 1):
        _ok = False
        with db_lock:
            try:
                _c = _rt_db.cursor()
                _ok = _persist_cascade_failure_phase(_c, event_seq, reason=reason)
                _rt_db.commit()
            except Exception as _e:
                _rt_db.rollback()
                _last_error = _e
                log.warning(f"_persist_cascade_failure_phase_with_retry: seq={event_seq} "
                            f"attempt={_attempt}/{_attempts} failed: {_e}")
                _ok = False
        if _ok:
            return True
        if _attempt < _attempts:
            time.sleep(_cascade.atomic_retry_delay(_attempt))
    _cascade_metrics.observe_failed(
        "db_error" if _last_error is None
        else _cascade_metrics.classify_failure(_last_error),
        stage="cascade_failure_phase")
    log.error(f"_persist_cascade_failure_phase_with_retry: exhausted for seq={event_seq}; "
              f"failure_phase={_cascade.FAILURE_PHASE_CASCADE_CONVERGE} not persisted "
              f"after {_attempts} attempts")
    return False


def _persist_cascade_failure_phase_deferred(event_seq, *, reason: str = "") -> bool:
    try:
        with db_lock:
            _c0 = _rt_db.cursor()
            if _persist_cascade_failure_phase(_c0, event_seq, reason=reason):
                _rt_db.commit()
                return True
            _rt_db.rollback()
    except Exception:
        try:
            _rt_db.rollback()
        except Exception:
            pass
    _deadline = time.monotonic() + _cascade.lock_retry_total_seconds()
    _attempt = 0
    _last: BaseException | None = None
    while True:
        _attempt += 1
        _exc: BaseException | None = None
        _ok = False
        with db_lock:
            _c = _rt_db.cursor()
            try:
                _ok = _write_cascade_failure_phase(_c, event_seq, reason=reason)
                _rt_db.commit()
            except Exception as _e:
                _exc = _e
                try:
                    _rt_db.rollback()
                except Exception:
                    pass
        if _exc is None:
            if _ok:
                return True
            _cascade_metrics.observe_failed("unknown_column",
                                            stage="cascade_failure_phase")
            log.warning(f"_persist_cascade_failure_phase: no failure_info column for "
                        f"seq={event_seq}; attribution not persisted")
            return False
        _last = _exc
        if not _cascade.is_db_lock_error(_exc):
            break
        _delay = _cascade.lock_retry_delay(_attempt)
        if (time.monotonic() + _delay >= _deadline
                or _attempt >= _cascade.lock_retry_attempts()):
            break
        time.sleep(_delay)
    _reason = _cascade_metrics.classify_failure(_last)
    _cascade_metrics.observe_failed(_reason, stage="cascade_failure_phase")
    log.error(f"_persist_cascade_failure_phase: still failing for seq={event_seq} "
              f"after {_attempt} attempt(s) outside the terminal transaction | "
              f"reason={_reason} | error={_last}")
    return False


class CascadeSqlArityError(RuntimeError):
    pass


def _count_qmark_placeholders(sql: str) -> int:
    _n, _quote, _i = 0, None, 0
    while _i < len(sql):
        _ch = sql[_i]
        if _quote:
            if _ch == _quote and sql[_i - 1:_i] != "\\":
                _quote = None
        elif _ch in "'\"`":
            _quote = _ch
        elif _ch == "?":
            _n += 1
        _i += 1
    return _n


def _assert_sql_arity(sql: str, params, *, context: str = "", event_seq=0,
                      columns=None) -> None:
    _n_ph = _count_qmark_placeholders(sql)
    _n_p = len(params or ())
    if _n_ph != _n_p:
        _cols = ",".join(columns or []) or "-"
        raise CascadeSqlArityError(
            f"placeholder/param arity mismatch: placeholders={_n_ph} params={_n_p} "
            f"| context={context or '-'} | event_seq={event_seq} | columns={_cols} "
            f"| sql={sql[:240]}")


_CASCADE_TERMINAL_UPDATE_SPECS: tuple = (
    ("status", "status=?", True),
    ("exit_code", "exit_code=?", True),
    ("completed_at", "completed_at=?", True),
    ("result", "result=?", True),
    ("structured_output", "structured_output=COALESCE(?, structured_output)", True),
    ("cascade_reason", "cascade_reason=?", True),
    ("report_missing", "report_missing=1", False),
    ("triggered_by", "triggered_by=?", True),
    ("cascade_task_status", "cascade_task_status=?", True),
    ("cascade_prev_event_status", "cascade_prev_event_status=?", True),
    ("failure_info", "failure_info=?", True),
)


def _build_cascade_terminal_update(cols: set, values: dict):
    _known = set(cols or ())
    _sets, _params, _written = [], [], []
    for _col, _frag, _has_param in _CASCADE_TERMINAL_UPDATE_SPECS:
        if _known and _col not in _known:
            continue
        if _col == "failure_info" and _col not in values:
            continue
        _sets.append(_frag)
        _written.append(_col)
        if _has_param:
            _params.append(values.get(_col))
    if not _sets:
        raise RuntimeError(f"events no writable terminal column: probed={sorted(_known)}")
    _missing = [c for c in _EVENTS_CASCADE_COLUMNS if _known and c not in _known]
    _sql = f"UPDATE events SET {', '.join(_sets)} WHERE seq=?"
    _all_params = _params + [values.get("event_seq")]
    _assert_sql_arity(_sql, _all_params, context="events terminal update",
                      event_seq=values.get("event_seq") or 0, columns=_written)
    return (_sql, _all_params, _missing)


def _release_event_active_guard(cursor, event_seq: int, triggered_by: str,
                                task_status: str) -> bool:
    try:
        _g = cursor.execute(
            "SELECT repo_key, issue_id, agent_type, scene_id FROM events WHERE seq=?",
            (event_seq,)).fetchone()
        if not _g:
            return False
        cursor.execute(
            "DELETE FROM event_active_guard WHERE repo_key=? AND issue_id=? "
            "AND agent_type=? AND seq=?",
            (_g[0], _g[1] or "#0", _g[2] or "", event_seq))
        _cascade.record_compensation(
            agent_type=_g[2] or "", scene_id=(_g[3] if len(_g) > 3 else "") or "",
            triggered_by=triggered_by, task_status=task_status)
        return True
    except Exception as _ge:
        _reason = _cascade_metrics.classify_failure(_ge)
        _cascade_metrics.observe_failed(_reason, stage="guard")
        log.error(f"_cascade_event_terminal: failed for event {event_seq} -> guard release "
                  f"| stage=guard reason={_reason} | error={_ge}")
        return False


def _cascade_event_terminal_impl(cursor, event_seq: int, status: str, exit_code: int = None,
                                 triggered_by: str = _cascade.TRIGGER_UPDATE_TASK_STATUS,
                                 task_status: str = "", task_result_text: str = None,
                                 task_id: str = "", failure_phase: str = "",
                                 finish_reason: str = "", stalled=None,
                                 failure_error_type: str = "",
                                 failure_message: str = "",
                                 ignore_backoff: bool = False):
    cursor = _as_terminal_cursor(cursor)
    if not ignore_backoff and _cascade_in_backoff(event_seq):
        log.debug(f"_cascade_event_terminal: event {event_seq} in failure backoff window, skip")
        return CASCADE_SKIPPED
    if task_id and _cascade.is_detailed_terminal_in_progress(task_id):
        log.info(f"_cascade_event_terminal: skip cascade for event {event_seq} "
                 f"(task {task_id} detailed terminal write in progress, Issue #4522)")
        return CASCADE_SKIPPED
    try:
        cursor.execute("SELECT status FROM events WHERE seq=?", (event_seq,))
        row = cursor.fetchone()
        if not row:
            _cascade_clear_failure(event_seq)
            return False
        _prev_event_status = row[0] or ""
        if _prev_event_status in _TERMINAL_STATUSES:
            _cascade_clear_failure(event_seq)
            return False
        _task_status = (task_status or status or "").strip()
        _real = _cascade_real_result(cursor, event_seq, task_result_text, task_id=task_id)
        _orig = _fetch_original_task_failure(cursor, event_seq, task_id)
        from src.domains.runtime.agents.failure_info import (
            ACTIVE_EVENT_STATUSES, ERROR_KIND_NO_PROGRESS_HANG,
            normalize_task_errors, stall_evidence, terminal_task_errors)
        _orig_errors = normalize_task_errors(_orig.get("errors"))
        _orig_terminal_errors = terminal_task_errors(_orig_errors)
        _orig_stall = stall_evidence(_orig_errors)
        if (triggered_by == _cascade.TRIGGER_SWEEPER
                and _has_active_sibling_task(cursor, event_seq, task_id)):
            log.info(f"_cascade_event_terminal: event {event_seq} still has an active "
                     f"controller task, sweeper leaves convergence to it")
            return CASCADE_SKIPPED
        _orig_missing = (not _orig_terminal_errors
                         and not str(_orig.get("result_text") or "").strip())
        _prev_phase = ""
        _prev_error_code = ""
        if not _real:
            _prev_phase, _prev_error_code = _event_failure_attribution(cursor, event_seq)
        _prev_unconverged = (
            _prev_phase == _cascade.FAILURE_PHASE_CASCADE_CONVERGE
            or _prev_error_code == _cascade.ERROR_CODE_CASCADE_CONVERGE)
        _cascade_attr = bool(_prev_unconverged
                             or failure_phase == _cascade.FAILURE_PHASE_CASCADE_CONVERGE)
        if _cascade_attr:
            _comp_reason = _cascade.FAILURE_PHASE_CASCADE_CONVERGE
        elif failure_phase:
            _comp_reason = failure_phase
        elif _task_status == "cancelled":
            _comp_reason = "cancelled"
        elif _orig_stall.get("stalled"):
            _comp_reason = str(_orig_stall.get("reason") or ERROR_KIND_NO_PROGRESS_HANG)
        else:
            _comp_reason = ""
        if (not _comp_reason and not _real and _orig_missing
                and _task_status == "failed"
                and (_prev_event_status or "") in ACTIVE_EVENT_STATUSES):
            _comp_reason = ERROR_KIND_NO_PROGRESS_HANG
        _outcome = _cascade.converge_terminal(
            task_status=_task_status, prev_event_status=_prev_event_status,
            triggered_by=triggered_by, real_result=_real,
            original_errors=_orig_terminal_errors,
            original_reason=_comp_reason)
        _event_status = _outcome["event_status"]
        _event_exit = _outcome["exit_code"]
        _reason = _outcome["cascade_reason"]
        _result = _outcome["result"]
        _structured = _outcome["structured_output"]
        _now = datetime.now(timezone.utc).isoformat()
        _failure_info = None
        try:
            from src.domains.runtime.event_store import _events_column_exists
            if _events_column_exists(cursor, "failure_info"):
                from src.domains.runtime.engine.finish_reason import (
                    FINISH_BLOCKED_PERMISSION, FINISH_CANCELLED, FINISH_FAILED,
                    FINISH_STALLED, FINISH_TIMEOUT, terminal_fields,
                )
                _terminal_reasons = (FINISH_TIMEOUT, FINISH_STALLED,
                                     FINISH_BLOCKED_PERMISSION, FINISH_CANCELLED,
                                     FINISH_FAILED)
                _explicit_reason = (finish_reason
                                    if finish_reason in _terminal_reasons else "")
                _phase_hint = ("" if _explicit_reason == FINISH_FAILED
                               else _explicit_reason) or failure_phase
                if _cascade_attr:
                    _phase_hint = _cascade.FAILURE_PHASE_CASCADE_CONVERGE
                if not _phase_hint and _orig_stall.get("stalled"):
                    _phase_hint = "stalled"
                _pre_fi = None
                if _explicit_reason or _phase_hint:
                    _pre_fi = {}
                    if _explicit_reason:
                        _pre_fi["finish_reason"] = _explicit_reason
                    if _phase_hint:
                        _pre_fi["phase"] = _phase_hint
                _pre_terms = terminal_fields(
                    status=_task_status, exit_code=_event_exit, result=_result,
                    failure_info=_pre_fi, stalled=stalled)
                if (_event_status == "failed" or _pre_terms.get("stalled")
                        or _explicit_reason
                        or _prev_unconverged
                        or _pre_terms.get("finish_reason") in _terminal_reasons):
                    _agent = _runtime = ""
                    _has_runtime = _events_column_exists(cursor, "runtime")
                    _meta = cursor.execute(
                        "SELECT agent_type" + (", runtime" if _has_runtime else "")
                        + " FROM events WHERE seq=?", (event_seq,)).fetchone()
                    if _meta:
                        _agent = str(_meta[0] or "")
                        _runtime = str(_meta[1] or "") if _has_runtime else ""
                    from src.domains.runtime.agents.failure_info import (
                        failure_info_for_compensation, failure_info_json)
                    if not _phase_hint and _event_status == "completed":
                        _phase_hint = "stream"
                    _orig_id = _orig.get("id") or task_id
                    _orig_exit = _orig.get("exit_code")
                    if _orig_exit is None:
                        _orig_exit = _event_exit
                    _fi = failure_info_for_compensation(
                        task_status=_task_status,
                        errors=_orig.get("errors"),
                        result=_orig.get("result_text") or "",
                        exit_code=_orig_exit,
                        phase=_phase_hint, agent=_agent, runtime=_runtime,
                        last_known_event={"status": _prev_event_status,
                                          "seq": event_seq},
                        original_task_id=_orig_id,
                        original_event_seq=event_seq,
                        original_stalled=(_orig_stall.get("stalled") or None),
                        original_finish_reason=_explicit_reason or "",
                        original_terminal=True)
                    if _cascade_attr:
                        _fi["error_code"] = _cascade.ERROR_CODE_CASCADE_CONVERGE
                        _fi["phase"] = _cascade.FAILURE_PHASE_CASCADE_CONVERGE
                        _fi["original_report_missing"] = False
                    _terms = terminal_fields(
                        status=_task_status, exit_code=_event_exit, result=_result,
                        failure_info=_fi, stalled=stalled)
                    _fi.update(_terms)
                    if failure_error_type:
                        _fi["error_type"] = failure_error_type
                    if failure_message:
                        _fi["message"] = failure_message
                    if _task_status == TASK_TIMEOUT_FAILED:
                        _fi["completion_reason"] = "timeout"
                    _failure_info = failure_info_json(_fi)
        except Exception as _fe:
            log.warning(f"_cascade_event_terminal: build failure_info failed "
                        f"for seq={event_seq}: {_fe}")
    except Exception as _e:
        _reason = _cascade_metrics.classify_failure(_e)
        _cascade_metrics.observe_failed(_reason, stage="prepare")
        _should_log, _attempt, _delay = _cascade_note_failure(
            event_seq, (task_status or status or ""),
            f"prepare:{_reason}:{type(_e).__name__}",
            lock=_cascade.is_db_lock_error(_e))
        if _should_log:
            log.error(f"_cascade_event_terminal: failed for event {event_seq} -> {status} "
                      f"| stage=prepare reason={_reason} | attempt={_attempt} "
                      f"backoff={_delay:.0f}s | error={_e}")
        return False

    _values = {
        "event_seq": event_seq,
        "status": _event_status,
        "exit_code": _event_exit,
        "completed_at": _now,
        "result": _result,
        "structured_output": _structured,
        "cascade_reason": _reason,
        "triggered_by": triggered_by or "",
        "cascade_task_status": _task_status,
        "cascade_prev_event_status": _prev_event_status,
    }
    if _failure_info is not None:
        _values["failure_info"] = _failure_info
    _missing: list = []
    try:
        _sql, _params, _missing = _build_cascade_terminal_update(_events_columns(), _values)
        try:
            cursor.execute(_sql, _params)
        except Exception as _ue:
            if not _is_missing_column_error(_ue):
                raise
            _invalidate_table_columns("events")
            _sql, _params, _missing = _build_cascade_terminal_update(_events_columns(), _values)
            cursor.execute(_sql, _params)
    except Exception as _e:
        _reason = _cascade_metrics.classify_failure(_e)
        _cascade_metrics.observe_failed(_reason, stage="update")
        _should_log, _attempt, _delay = _cascade_note_failure(
            event_seq, _task_status, f"update:{_reason}:{type(_e).__name__}",
            lock=_cascade.is_db_lock_error(_e))
        if _should_log:
            log.error(f"_cascade_event_terminal: failed for event {event_seq} -> {status} "
                      f"| stage=update reason={_reason} "
                      f"missing_columns={','.join(_missing) or '-'} "
                      f"| attempt={_attempt} backoff={_delay:.0f}s | error={_e}")
        return False
    finally:
        _release_event_active_guard(cursor, event_seq, triggered_by, _task_status)
    _cascade_clear_failure(event_seq)
    _cascade_metrics.observe_report(
        backfilled=(_reason == _cascade.REASON_BACKFILLED),
        attributed=bool(_comp_reason))
    if _event_status == "failed":
        try:
            _evt = cursor.execute(
                "SELECT repo_key, issue_id FROM events WHERE seq=?",
                (event_seq,)).fetchone()
            if _evt and _evt[0]:
                from src.domains.runtime.issues_center import (
                    mark_issue_failed_with_cursor)
                mark_issue_failed_with_cursor(
                    cursor, _evt[0] or "", _evt[1] or "", event_seq)
        except Exception as _ife:
            log.warning(f"_cascade_event_terminal: issue failed writeback "
                        f"failed seq={event_seq}: {_ife}")
    if _missing:
        _missing_label = _cascade_metrics.observe_degraded(_missing)
        log.warning(f"_cascade_event_terminal: degraded for event {event_seq} -> {status} "
                    f"| missing_columns={_missing_label} | wrote only existing columns "
                    f"| fix: apply migration 202611250001 (events cascade columns)")
    return True


_EVENT_ACTIVE_STATUSES = ("pending", "running", "dispatched")

RECONVERGE_SCAN_LIMIT = 200


def reconverge_terminal_gaps(seqs=None, limit: int = RECONVERGE_SCAN_LIMIT) -> dict:
    _terminal = tuple(TASK_TERMINAL_STATUSES)
    _act = tuple(_EVENT_ACTIVE_STATUSES)
    _sql = (
        "SELECT e.seq, t.id, t.created_at FROM events e JOIN agent_tasks t "
        "ON t.event_seq = e.seq "
        f"WHERE e.status IN ({','.join('?' * len(_act))}) "
        f"AND t.status IN ({','.join('?' * len(_terminal))})")
    _params: list = list(_act) + list(_terminal)
    _want = [int(s) for s in (seqs or ()) if str(s).strip()]
    if _want:
        _sql += f" AND e.seq IN ({','.join('?' * len(_want))})"
        _params.extend(_want)
    _sql += " ORDER BY t.created_at DESC, e.seq DESC LIMIT ?"
    _params.append(max(1, int(limit)))

    _targets: list = []
    _seen: set = set()
    try:
        with db_lock:
            _rows = _rt_db.cursor().execute(_sql, _params).fetchall()
    except Exception as _e:
        log.error(f"reconverge_terminal_gaps: scan failed | error={_e}")
        return {"scanned": 0, "converged": 0, "noop": 0, "results": [],
                "error": str(_e)}
    for _row in _rows or ():
        _seq = _row[0]
        if _seq in _seen:
            continue
        _seen.add(_seq)
        _targets.append((_seq, _row[1]))

    _results: list = []
    _converged = _noop = 0
    for _seq, _task_id in _targets:
        try:
            _r = converge_event_to_task(_task_id)
        except Exception as _e:
            log.error(f"reconverge_terminal_gaps: seq={_seq} task={_task_id} failed | error={_e}")
            _results.append({"seq": _seq, "task_id": _task_id, "status": "failed",
                             "error": str(_e)})
            continue
        if _r.get("status") == "converged":
            _converged += 1
        elif _r.get("status") == "noop":
            _noop += 1
        _results.append({"seq": _seq, "task_id": _task_id, "status": _r.get("status", ""),
                         "cascade_reason": _r.get("cascade_reason", ""),
                         "event_status_after": _r.get("event_status_after", "")})
    if _targets:
        log.info(f"reconverge_terminal_gaps: scanned={len(_targets)} converged={_converged} "
                 f"noop={_noop} (Issue #3877 compensation)")
    return {"scanned": len(_targets), "converged": _converged, "noop": _noop,
            "results": _results}


def _recover_orphan_event_terminal(cursor, event_seq: int, *, reason: str, phase: str,
                                   exit_code: int = 1,
                                   statuses=("pending", "running")) -> int:
    _failure_sql = ""
    _failure_param = ()
    try:
        from src.domains.runtime.event_store import _events_column_exists
        if _events_column_exists(cursor, "failure_info"):
            _agent = _runtime = ""
            _has_runtime = _events_column_exists(cursor, "runtime")
            _meta = cursor.execute(
                "SELECT agent_type" + (", runtime" if _has_runtime else "")
                + " FROM events WHERE seq=?", (event_seq,)).fetchone()
            if _meta:
                _agent = str(_meta[0] or "")
                _runtime = str(_meta[1] or "") if _has_runtime else ""
            from src.domains.runtime.agents.failure_info import (
                failure_info_for_cascade, failure_info_json)
            _fi = failure_info_for_cascade(
                result=reason, exit_code=exit_code, phase=phase,
                agent=_agent, runtime=_runtime)
            _failure_sql = ", failure_info=?"
            _failure_param = (failure_info_json(_fi),)
    except Exception as _fe:
        log.warning(f"_recover_orphan_event_terminal: build failure_info failed "
                    f"for seq={event_seq}: {_fe}")
    _placeholders = ",".join("?" for _ in statuses)
    _now = datetime.now(timezone.utc).isoformat()
    cur = cursor.execute(
        "UPDATE events SET status='failed', exit_code=?, completed_at=?, result=?"
        + _failure_sql + f" WHERE seq=? AND status IN ({_placeholders})",
        (exit_code, _now, reason) + _failure_param + (event_seq, *statuses))
    _changed = getattr(cur, "rowcount", 0) or 0
    if _changed:
        try:
            _evt = cursor.execute(
                "SELECT repo_key, issue_id FROM events WHERE seq=?",
                (event_seq,)).fetchone()
            if _evt and _evt[0]:
                from src.domains.runtime.issues_center import mark_issue_failed_with_cursor
                mark_issue_failed_with_cursor(cursor, _evt[0] or "", _evt[1] or "", event_seq)
        except Exception as _ife:
            log.warning(f"_recover_orphan_event_terminal: issue failed writeback "
                        f"failed seq={event_seq}: {_ife}")
    return _changed


def mark_task_takeover(task_id: str) -> dict:
    task = get_task(task_id)
    if not task:
        return {"status": "not_found", "task_id": task_id}
    seq = task.get("event_seq") or 0
    if not seq:
        return {"status": "no_event", "task_id": task_id}
    from src.kernel.lock_instrument import event_lock
    with db_lock, event_lock(seq):
        c = _rt_db.cursor()
        c.execute("SELECT status FROM events WHERE seq=?", (seq,))
        row = c.fetchone()
        if not row:
            return {"status": "event_missing", "task_id": task_id, "event_seq": seq}
        before = row[0]
        c.execute("UPDATE events SET status='takeover', completed_at='' WHERE seq=?", (seq,))
        _rt_db.commit()
    return {"status": "marked", "task_id": task_id, "event_seq": seq,
            "before": before, "after": "takeover"}


def converge_event_to_task(task_id: str) -> dict:
    task = get_task(task_id)
    if not task:
        return {"status": "not_found", "task_id": task_id}
    _seq = task.get("event_seq") or 0
    _task_status = task.get("status") or ""
    if not _seq:
        return {"status": "no_event", "task_id": task_id, "task_status": _task_status}
    if _task_status not in TASK_TERMINAL_STATUSES:
        return {"status": "task_not_terminal", "task_id": task_id,
                "task_status": _task_status, "event_seq": _seq}
    _attempts = _cascade.atomic_retry_attempts()
    before = ""
    converged = False
    _after_row = None
    _retry_exhausted = False
    _lock_deadline = 0.0
    _phase_pending_reason = ""
    _attempt = 0
    while True:
        _attempt += 1
        _rollback = False
        _retry_delay = 0.0
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT status FROM events WHERE seq=?", (_seq,))
            row = c.fetchone()
            _cur_before = row[0] if row else "(missing)"
            if not before:
                before = _cur_before
            if row and (_cur_before or "") in _TERMINAL_STATUSES:
                converged = False
                try:
                    _after_row = c.execute(
                        "SELECT status, cascade_reason, report_missing, triggered_by, "
                        "cascade_task_status, cascade_prev_event_status FROM events WHERE seq=?",
                        (_seq,)).fetchone()
                except Exception:
                    _after_row = None
                break
            from src.domains.runtime.engine.finish_reason import terminal_fields
            _terms = terminal_fields(
                status=_task_status, exit_code=task.get("exit_code"),
                errors=task.get("errors"), result=task.get("result_text") or "",
                task_status=_task_status)
            _prev_failure_phase = _event_failure_phase(c, _seq)
            if _prev_failure_phase != _cascade.FAILURE_PHASE_CASCADE_CONVERGE:
                _prev_failure_phase = ""
            converged = bool(_cascade_event_terminal(
                c, _seq, _task_status, exit_code=task.get("exit_code"),
                triggered_by=_cascade.TRIGGER_CONVERGE_EVENT,
                task_result_text=task.get("result_text") or "",
                task_id=task_id,
                failure_phase=("cancelled" if (_task_status or "").strip() == "cancelled" else ""),
                finish_reason=_terms["finish_reason"],
                stalled=_terms["stalled"],
                ignore_backoff=True))
            if (_event_needs_convergence(c, _seq)
                    and not _cascade.is_detailed_terminal_in_progress(task_id)):
                _retry, _retry_delay, _lock_deadline = _cascade_retry_decision(
                    _seq, _attempt, _lock_deadline, _attempts)
                if _retry:
                    _rollback = True
                else:
                    _phase_reason = (
                        f"task={task_id} terminal={_task_status} but event "
                        f"terminal cascade failed after {_attempt} attempts")
                    if not _persist_cascade_failure_phase(c, _seq,
                                                          reason=_phase_reason):
                        _phase_pending_reason = _phase_reason
                    _retry_exhausted = True
            if _rollback:
                db.rollback()
            else:
                db.commit()
                try:
                    _after_row = c.execute(
                        "SELECT status, cascade_reason, report_missing, triggered_by, "
                        "cascade_task_status, cascade_prev_event_status FROM events WHERE seq=?",
                        (_seq,)).fetchone()
                except Exception as _re:
                    log.warning(f"converge_event_to_task: attribution readback failed seq={_seq}: {_re}")
                    _after_row = None
                break
        _cascade_retry_sleep(_seq, _attempt, _retry_delay, what="converge_event_to_task")
    if _phase_pending_reason:
        _persist_cascade_failure_phase_deferred(_seq, reason=_phase_pending_reason)
    _after = (_after_row[0] if _after_row else before)
    if converged:
        try:
            from src.domains.runtime.event_store import _drain_a2a_queue_after_terminal
            _drain_a2a_queue_after_terminal(_seq)
        except Exception as _qe:
            log.warning(f"converge_event_to_task: a2a queue drain failed: {_qe}")
    _status_out = "failed" if _retry_exhausted else ("converged" if converged else "noop")
    if _retry_exhausted:
        log.error(f"converge_event_to_task: cascade retries exhausted for seq={_seq} "
                  f"task={task_id}; failure_phase="
                  f"{_cascade.FAILURE_PHASE_CASCADE_CONVERGE}")
    return {"status": _status_out,
            "task_id": task_id, "task_status": _task_status, "event_seq": _seq,
            "event_status_before": before,
            "event_status_after": _after,
            "cascade_reason": (_after_row[1] if _after_row else "") or "",
            "report_missing": int((_after_row[2] if _after_row else 0) or 0),
            "triggered_by": (_after_row[3] if _after_row else "") or "",
            "cascade_task_status": (_after_row[4] if _after_row else "") or "",
            "cascade_prev_event_status": (_after_row[5] if _after_row else "") or ""}


_TASK_STATUS_SMALL_COLS = ("exit_code", "failure_category")
_TASK_STATUS_BIG_COLS = ("result_text", "usage_json", "errors", "stderr")

_task_big_pending_guard = threading.Lock()
_task_big_pending: set[str] = set()


def _task_big_mark_pending(task_id: str) -> None:
    with _task_big_pending_guard:
        _task_big_pending.add(str(task_id))


def _task_big_is_pending(task_id: str) -> bool:
    with _task_big_pending_guard:
        return str(task_id) in _task_big_pending


def _task_big_clear_pending(task_id: str) -> None:
    with _task_big_pending_guard:
        _task_big_pending.discard(str(task_id))


def pending_task_big_count() -> int:
    with _task_big_pending_guard:
        return len(_task_big_pending)


def _task_write_lockfree() -> bool:
    try:
        from src.kernel.session_manager import _is_mysql_backend
        return _is_mysql_backend()
    except Exception:
        return False


def _write_task_big_fields(task_id: str, cols: dict, only_nonterminal: bool = True) -> bool:
    try:
        sets = ", ".join(f"{col}=?" for col in cols)
        params = [cols[col] for col in cols] + [task_id]
        sql = f"UPDATE agent_tasks SET {sets} WHERE id=?"
        if only_nonterminal:
            marks = ",".join("?" for _ in TASK_TERMINAL_STATUSES)
            sql += f" AND status NOT IN ({marks})"
            params += list(TASK_TERMINAL_STATUSES)
        if _task_write_lockfree():
            c = _rt_db.cursor()
            c.execute(sql, params)
            _rt_db.commit()
        else:
            with db_lock:
                c = _rt_db.cursor()
                c.execute(sql, params)
                _rt_db.commit()
        return True
    except Exception as _e:
        log.warning(f"update_task_status: write big fields failed for {task_id}: {_e}")
        return False


def task_owned_by_credential(task_id, credential_id) -> tuple:
    try:
        with db_lock:
            c = _rt_db.cursor()
            row = c.execute(
                "SELECT t.runtime_id, r.credential_id "
                "FROM agent_tasks t LEFT JOIN agent_runtimes r ON r.id = t.runtime_id "
                "WHERE t.id=?",
                (task_id,)).fetchone()
            if not row:
                return False, "task_not_found"
            _rid = int(row[0] or 0)
            if _rid <= 0:
                return False, "no_engine_bound"
            if row[1] is None:
                return False, "runtime_not_found"
            _cid = int(row[1] or 0)
            _caller = int(credential_id or 0)
            if _cid and _caller and _cid != _caller:
                return False, "credential_mismatch"
            return True, ""
    except Exception as e:
        log.warning(f"task_owned_by_credential({task_id},{credential_id}) failed, "
                    f"fail-open: {e}")
        return True, ""


def _is_db_locked(exc: BaseException) -> bool:
    try:
        from src.api.exception_handlers import is_db_busy_error
        return is_db_busy_error(exc)
    except Exception:
        return False


def _terminal_writeback_retry_attempts() -> int:
    return _env_int("GRAPE_TERMINAL_WRITEBACK_RETRY_ATTEMPTS", 3)


def _terminal_writeback_retry_delay(attempt: int) -> float:
    from src.kernel.env_values import env_float
    base = env_float("GRAPE_TERMINAL_WRITEBACK_RETRY_DELAY_S", 1.0, minimum=0.0)
    return base * max(1, int(attempt))


def _terminal_writeback_replay_attempts() -> int:
    return _env_int("GRAPE_TERMINAL_WRITEBACK_MAX_ATTEMPTS", 3)


def _read_task_started_at(task_id):
    try:
        c = _rt_db.cursor()
        c.execute("SELECT started_at FROM agent_tasks WHERE id=?", (task_id,))
        row = c.fetchone()
        return str(row[0] or "") if row else None
    except Exception:
        return None


def update_task_status(task_id, status, **kw):
    if not str(task_id or "").strip():
        return None
    _attempts = _terminal_writeback_retry_attempts()
    _last = None
    for _attempt in range(1, _attempts + 1):
        try:
            return _update_task_status_once(task_id, status, **kw)
        except Exception as _exc:
            if not _is_db_locked(_exc):
                raise
            _last = _exc
            try:
                _rt_db.rollback()
            except Exception as _swallow_e:
                log.warning(f"update_task_status: swallowed exception: {_swallow_e}")
                _record_swallowed("service.update_task_status")
            if _attempt < _attempts:
                _delay = _terminal_writeback_retry_delay(_attempt)
                log.warning(f"update_task_status: db locked for task {task_id} "
                            f"(attempt {_attempt}/{_attempts}), retry in {_delay:.2f}s")
                if _delay:
                    time.sleep(_delay)
    log.error(f"update_task_status: db stayed locked for task {task_id} after "
              f"{_attempts} attempt(s)")
    if status not in TASK_TERMINAL_STATUSES:
        raise _last
    log.error(f"update_task_status: deferring terminal write task {task_id} to journal")
    from src.domains.runtime.engine import terminal_writeback as _twb
    _started_at = _read_task_started_at(task_id)
    _path = _twb.defer(task_id, status, kw, started_at=_started_at or "",
                       error=str(_last or ""))
    if not _path:
        log.error(f"update_task_status: cannot journal terminal write task {task_id}; "
                  f"surfacing lock error to caller")
        raise _last
    return {"status": "deferred", "task_id": task_id}


def _mark_terminal_writeback_failed(task_id, status, record, exc) -> bool:
    reason = f"终态写回失败（原状态={status}）：{exc}"[:500]
    errors = json.dumps([{
        "code": "TERMINAL_WRITEBACK_FAILED",
        "message": reason,
        "intended_status": status,
    }], ensure_ascii=False)
    _blocked_kw = {"exit_code": 1, "result_text": reason, "errors": errors,
                   "failure_category": "terminal_writeback_failed"}
    _started_at = str((record or {}).get("started_at") or "")
    if _started_at:
        _blocked_kw["expect_started_at"] = _started_at
    try:
        _update_task_status_once(task_id, TASK_BLOCKED, **_blocked_kw)
    except Exception as e:
        log.error(f"terminal writeback: mark blocked failed task={task_id}: {e}")
        return False
    log.error(f"terminal writeback: task={task_id} intended={status} could not be "
              f"written after {record.get('attempts')} replay(s); marked blocked")
    return True


def flush_deferred_terminal_writes() -> dict:
    from src.domains.runtime.engine import terminal_writeback as _twb
    _max_attempts = _terminal_writeback_replay_attempts()
    stats = {"replayed": 0, "skipped": 0, "failed": 0, "blocked": 0}
    for record in _twb.pending():
        task_id = str(record.get("task_id") or "")
        status = str(record.get("status") or "")
        kwargs = dict(record.get("kwargs")) if isinstance(record.get("kwargs"), dict) else {}
        _started_at = str(record.get("started_at") or "")
        if not task_id or status not in TASK_TERMINAL_STATUSES:
            _twb.resolve(record)
            continue
        if _started_at:
            _current = _read_task_started_at(task_id)
            if _current is not None and _current != _started_at:
                log.info(f"terminal writeback: task={task_id} execution superseded "
                         f"(started_at changed), drop stale {status}")
                _twb.resolve(record)
                stats["skipped"] += 1
                continue
            kwargs["expect_started_at"] = _started_at
        try:
            _update_task_status_once(task_id, status, **kwargs)
        except Exception as exc:
            attempts_after = int(record.get("attempts") or 0) + 1
            record = _twb.bump(record, str(exc))
            if _is_db_locked(exc) or attempts_after < _max_attempts:
                stats["failed"] += 1
                continue
            if _mark_terminal_writeback_failed(task_id, status, record, exc):
                _twb.resolve(record)
                stats["blocked"] += 1
            else:
                stats["failed"] += 1
            continue
        _twb.resolve(record)
        stats["replayed"] += 1
        log.info(f"terminal writeback: replayed task={task_id} status={status}")
    return stats


def _update_task_status_once(task_id, status, **kw):
    _cascade_trigger = kw.get("cascade_trigger") or _cascade.TRIGGER_UPDATE_TASK_STATUS
    _expect_started_at = kw.get("expect_started_at")
    _expect_started_at_is_null = bool(kw.get("expect_started_at_is_null"))
    from src.kernel.lock_instrument import lock_owner
    _big_cols = {col: kw[col] for col in _TASK_STATUS_BIG_COLS if col in kw}
    with lock_owner(f"update_task_status:{task_id}"), db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT status, runtime_id, started_at FROM agent_tasks WHERE id=?",
                  (task_id,))
        row = c.fetchone()
        if not row:
            return
        if _expect_started_at is not None and str(row[2] or "") != str(_expect_started_at):
            log.info(f"update_task_status: optimistic started_at guard missed for task "
                     f"{task_id} (execution superseded), skip")
            return
        if _expect_started_at_is_null and str(row[2] or "").strip():
            log.info(f"update_task_status: optimistic started_at(is null) guard missed for "
                     f"task {task_id} (execution superseded), skip")
            return
        if row[0] in TASK_TERMINAL_STATUSES:
            if _big_cols and _task_big_is_pending(task_id):
                if _write_task_big_fields(task_id, _big_cols, only_nonterminal=False):
                    _task_big_clear_pending(task_id)
                    log.info(f"update_task_status: backfilled pending big fields "
                             f"for terminal task {task_id}")
            return
    _big_ok = True
    if _big_cols:
        _big_ok = _write_task_big_fields(task_id, _big_cols, only_nonterminal=True)
        if not _big_ok:
            _task_big_mark_pending(task_id)
            log.warning(f"update_task_status: big fields write failed, terminal still "
                        f"committed; pending backfill for task {task_id}")
    _cascade_attempts = _cascade.atomic_retry_attempts()
    _cascaded_seq = 0
    _cascade_retry_exhausted = False
    _cascade_lock_deadline = 0.0
    _cascade_phase_pending_reason = ""
    _cascade_failure_seq = 0
    _cascade_failure_phase_reason = ""
    row = None
    _attempt = 0
    while True:
        _attempt += 1
        _rollback = False
        _retry_delay = 0.0
        _cascaded_seq = 0
        with lock_owner(f"update_task_status:{task_id}"), db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT status, runtime_id, started_at FROM agent_tasks WHERE id=?", (task_id,))
            row = c.fetchone()
            if not row:
                return
            if row[0] in TASK_TERMINAL_STATUSES:
                return
            sets = ["status=?"]
            params = [status]
            _status_norm = str(status or "").strip().lower()
            if _status_norm == "running" and not str(kw.get("started_at") or "").strip():
                if not str(row[2] or "").strip():
                    sets.append("started_at=?")
                    params.append(datetime.now(timezone.utc).isoformat())
            if status in TASK_TERMINAL_STATUSES:
                sets.append("completed_at=?")
                params.append(kw.get("completed_at") or datetime.now(timezone.utc).isoformat())
            for col in _TASK_STATUS_SMALL_COLS:
                if col in kw:
                    sets.append(f"{col}=?")
                    params.append(kw[col])
            _where = "id=?"
            _where_params = [task_id]
            if _expect_started_at is not None:
                _where += " AND started_at=?"
                _where_params.append(_expect_started_at)
            elif _expect_started_at_is_null:
                _where += " AND (started_at IS NULL OR started_at='')"
            try:
                with bounded_lock_wait(c):
                    c.execute(f"UPDATE agent_tasks SET {', '.join(sets)} WHERE {_where}",
                              params + _where_params)
                    _updated = c.rowcount
            except Exception as _lock_e:
                from src.api.exception_handlers import is_db_busy_error
                if is_db_busy_error(_lock_e):
                    try:
                        _rt_db.rollback()
                    except Exception:
                        pass
                    log.warning(f"update_task_status: bounded row-lock wait exceeded for "
                                f"task {task_id} (status={status}), fail fast as db-busy: "
                                f"{_lock_e}")
                raise
            if ((_expect_started_at is not None or _expect_started_at_is_null)
                    and (_updated or 0) == 0):
                log.info(f"update_task_status: optimistic started_at guard missed for task "
                         f"{task_id} (execution superseded), skip terminal write")
                return
            if status == "running":
                try:
                    c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
                    _evt_seq = c.fetchone()
                    if _evt_seq and _evt_seq[0]:
                        c.execute(
                            "UPDATE events SET status='running', completed_at='' "
                            "WHERE seq=? AND status IN ('pending','running')",
                            (_evt_seq[0],))
                except Exception as _e:
                    log.warning(f"update_task_status: sync event running failed for task {task_id}: {_e}")
            if status in TASK_TERMINAL_STATUSES and row[1] and row[1] > 0:
                release_busy_slot(row[1], cursor=c)
                try:
                    from src.domains.runtime.engine import sandbox_queue as _sq_wake
                    _woken = _sq_wake.wake_earliest_queued(c, int(row[1]))
                    if _woken:
                        log.info(f"update_task_status: terminal release on runtime={row[1]}, "
                                 f"woke earliest queued task {_woken} (Issue #5400)")
                except Exception as _we:
                    log.warning(f"update_task_status: wake earliest queued failed for "
                                f"runtime {row[1]}: {_we}")
            if status in TASK_TERMINAL_STATUSES and row[1] and row[1] > 0:
                try:
                    from src.domains.runtime.engine import session_guard as _sg_out
                    _sg_out.note_claim_outcome(c, int(row[1]), status=status)
                except Exception as _sge:
                    log.debug(f"update_task_status: session claim outcome hook failed "
                              f"for task {task_id}: {_sge}")
            _event_seq = 0
            if status in TASK_TERMINAL_STATUSES:
                try:
                    _evt_row = c.execute(
                        "SELECT event_seq, repo_key, issue_id, agent_type "
                        "FROM agent_tasks WHERE id=?",
                        (task_id,)).fetchone()
                    _occ_event = None
                    if _evt_row and _evt_row[0]:
                        _occ_event = event_seq_owned_by_other_task(
                            c, _evt_row[0], repo_key=_evt_row[1], issue_id=_evt_row[2],
                            agent_type=_evt_row[3], exclude_task_id=task_id)
                        if _occ_event:
                            log.warning(
                                "update_task_status: event_seq unmapped, skip terminal "
                                f"cascade task_id={task_id} status={status} "
                                f"event_seq={_evt_row[0]} "
                                f"occupied_task_id={_occ_event.get('task_id') or '-'} "
                                "(seq owned by another task; not reusing it, Issue #6573)")
                    if _evt_row and _evt_row[0] and not _occ_event:
                        _event_seq = _evt_row[0]
                        from src.domains.runtime.engine.finish_reason import (
                            terminal_fields,
                        )
                        _phase = str(kw.get("failure_phase") or "").strip()
                        if not _phase and str(status or "").strip().lower() == "cancelled":
                            _phase = "cancelled"
                        _phase_info = {"phase": _phase} if _phase else None
                        _terms = terminal_fields(
                            status=status, exit_code=kw.get("exit_code"),
                            errors=kw.get("errors"), result=kw.get("result_text"),
                            failure_info=_phase_info,
                            task_status=status, stalled=kw.get("stalled"))
                        if _cascade_event_terminal(c, _event_seq, status,
                                                   exit_code=kw.get("exit_code"),
                                                   triggered_by=_cascade_trigger,
                                                   task_status=status,
                                                   task_result_text=kw.get("result_text"),
                                                   task_id=task_id,
                                                   failure_phase=_phase,
                                                   finish_reason=_terms["finish_reason"],
                                                   stalled=_terms["stalled"],
                                                   ignore_backoff=True):
                            _cascaded_seq = _event_seq
                            log.info(f"update_task_status: cascaded event {_event_seq} -> "
                                     f"{status} for task {task_id} "
                                     f"(Issue #587 convergence, trigger={_cascade_trigger})")
                except Exception as _ce:
                    log.warning(f"update_task_status: terminal cascade failed for task {task_id}: {_ce}")
            if (_event_seq and _event_needs_convergence(c, _event_seq)
                    and not _cascade.is_detailed_terminal_in_progress(task_id)):
                _retry, _retry_delay, _cascade_lock_deadline = _cascade_retry_decision(
                    _event_seq, _attempt, _cascade_lock_deadline, _cascade_attempts)
                if _retry:
                    _rollback = True
                else:
                    _phase_reason = (
                        f"task={task_id} terminal={status} but event terminal "
                        f"cascade failed after {_attempt} attempts")
                    if not _persist_cascade_failure_phase(c, _event_seq,
                                                          reason=_phase_reason):
                        _cascade_phase_pending_reason = _phase_reason
                    _cascade_failure_seq = _event_seq
                    _cascade_failure_phase_reason = _phase_reason
                    _cascade_retry_exhausted = True
            if _rollback:
                _rt_db.rollback()
            else:
                _rt_db.commit()
                break
        if _attempt < _cascade_attempts:
            _delay = _cascade.atomic_retry_delay(_attempt)
            log.warning(
                f"update_task_status: task {task_id} terminal convergence not atomic "
                f"(attempt {_attempt}/{_cascade_attempts}), rolled back, retry in "
                f"{_delay:.2f}s")
            time.sleep(_delay)
    if status in TASK_TERMINAL_STATUSES:
        try:
            from src.domains.runtime.engine import engine_session as _es_term
            _es_term.finish_session(
                task_id, generation=str(row[2] or "") if row else "",
                status=_es_term.STATUS_FINISHED if status == "completed"
                else _es_term.STATUS_ABORTED, reason=str(status or ""))
        except Exception as _es_term_e:
            log.debug(f"update_task_status: finish engine session skipped for "
                      f"task {task_id}: {_es_term_e}")
    # 任务终态提交后，用独立事务补写 failure_phase 归因；与失败的
    # events 终态 UPDATE 解耦，遇 1205 行锁可短退避重试，不再把归因一起丢掉。
    if _cascade_failure_seq and _cascade_failure_phase_reason:
        if not _persist_cascade_failure_phase_with_retry(
                _cascade_failure_seq, reason=_cascade_failure_phase_reason):
            log.warning(f"update_task_status: failure_phase attribution not persisted "
                        f"for event {_cascade_failure_seq} (task {task_id})")
    if _cascade_retry_exhausted:
        log.error(f"update_task_status: terminal convergence retries exhausted for task "
                  f"{task_id} (event still active); committed task {status} with "
                  f"failure_phase={_cascade.FAILURE_PHASE_CASCADE_CONVERGE}")
    if _big_cols and _big_ok:
        _task_big_clear_pending(task_id)
    if _cascaded_seq:
        try:
            from src.domains.runtime.event_store import _drain_a2a_queue_after_terminal
            _drain_a2a_queue_after_terminal(_cascaded_seq)
        except Exception as _qe:
            log.warning(f"update_task_status: a2a queue drain after cascade failed: {_qe}")
    _cascade_resume = False
    if status == "cancelled":
        try:
            from src.domains.runtime.engine import cascade_resume as _cr
            _cancel_origin = str(kw.get("cancel_origin") or "").strip().lower()
            _explicit_resume = bool(kw.get("resume_from_cascade"))
            _system_trigger = _cascade_trigger in (
                _cascade.TRIGGER_SWEEPER, _cascade.TRIGGER_CONVERGE_EVENT)
            _eligible = _explicit_resume or (
                _system_trigger
                and _cancel_origin != "user"
                and _cr.task_report_missing_cascade(task_id))
            if _eligible:
                _cascade_resume = _cr.mark_resume_from_cascade(
                    task_id, reason=str(kw.get("result_text") or "")[:200],
                    trigger=str(_cascade_trigger or ""))
        except Exception as _cre:
            log.warning(f"update_task_status: mark resume-from-cascade failed "
                        f"for {task_id}: {_cre}")
    if (status in TASK_TERMINAL_STATUSES and status != TASK_TIMEOUT_FAILED
            and not _cascade_resume):
        try:
            from src.kernel.auth_sdk.auth_token import revoke_session_token
            revoke_session_token(task_id)
        except Exception as e:
            log.warning(f"update_task_status: revoke session token failed for {task_id}: {e}")
    if status in TASK_TERMINAL_STATUSES:
        try:
            from src.domains.runtime.engine.health_scorer import record_task_completion
            record_task_completion(row[1], status)
        except Exception:
            pass


_SKIP_TAKEOVER_ABORT_ON_CANCEL = ContextVar("skip_takeover_abort_on_cancel", default=False)

QUEUE_REQUEUE_CODE = "RECENT_QUEUE_REQUEUE"
FORCE_REQUEUE_CODE = "RECENT_FORCE_REQUEUE"
_REQUEUE_GUARD_CODES = (FORCE_REQUEUE_CODE, QUEUE_REQUEUE_CODE)


def cancel_task(task_id):
    update_task_status(task_id, "cancelled", cancel_origin="user")
    if _SKIP_TAKEOVER_ABORT_ON_CANCEL.get():
        return
    try:
        from src.domains.runtime.engine.takeover import abort_active_takeover_for_task
        abort_active_takeover_for_task(task_id, reason="task_cancelled")
    except Exception as e:
        log.warning(f"cancel_task: abort active takeover failed task={task_id}: {e}")


SESSION_CONFLICT_MAX_RETRY = 3


def _conflict_engine_candidates(c, rejecting_rid, pool_ids_raw, pool_uids_raw, tags):
    ids = []
    if pool_ids_raw:
        try:
            for x in json.loads(pool_ids_raw):
                rid = int(x)
                if rid > 0 and rid != rejecting_rid:
                    ids.append(rid)
        except Exception:
            pass
    if not ids and pool_uids_raw:
        try:
            uids = [str(u) for u in json.loads(pool_uids_raw) if str(u)]
            if uids:
                ph = ",".join("?" * len(uids))
                rows = c.execute(
                    f"SELECT id FROM agent_runtimes WHERE COALESCE(engine_uid,'') IN ({ph}) "
                    "AND id<>?", (*uids, rejecting_rid)).fetchall()
                ids = [int(r[0]) for r in rows if r[0] and int(r[0]) != rejecting_rid]
        except Exception:
            pass
    if not ids:
        tagset = sorted({t for t in tags if t})
        if tagset:
            try:
                ph = ",".join("?" * len(tagset))
                rows = c.execute(
                    "SELECT DISTINCT runtime_id FROM engine_capabilities "
                    "WHERE enabled=1 AND runtime_id<>? AND tag IN (" + ph + ")",
                    (rejecting_rid, *tagset)).fetchall()
                ids = [int(r[0]) for r in rows if r[0] and int(r[0]) != rejecting_rid]
            except Exception:
                pass
    return sorted(set(ids))


def _requeue_session_conflict(task_id, row, expect_started_at):
    """会话串行槽冲突回炉：计数判死、保留排队基线、排除拒绝引擎后回队。"""
    from src.domains.runtime.engine.transient_retry import parse_task_errors, TASK_ERROR_SLOTS
    _now = datetime.now(timezone.utc).isoformat()
    _rejecting_rid = int((row or (0,))[0] or 0)
    with db_lock:
        c = _rt_db.cursor()
        cols = _table_columns("agent_tasks")
        _has_cnt = (not cols) or ("session_conflict_retry_count" in cols)
        _erow = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        entries = parse_task_errors(_erow[0] if _erow else None)
        used = 0
        if _has_cnt:
            try:
                _rc = c.execute(
                    "SELECT COALESCE(session_conflict_retry_count,0) FROM agent_tasks "
                    "WHERE id=?", (task_id,)).fetchone()
                used = int(_rc[0] or 0) if _rc else 0
            except Exception:
                _has_cnt = False
        if not _has_cnt:
            for e in entries:
                if isinstance(e, dict) and e.get("error_code") == "SESSION_SLOT_CONFLICT":
                    try:
                        used = max(used, int(e.get("count") or 0))
                    except Exception:
                        pass
        new_used = used + 1
        entries.append({"error_code": "SESSION_SLOT_CONFLICT",
                        "engine_id": _rejecting_rid, "count": new_used, "at": _now})
        _entries_json = json.dumps(entries[-TASK_ERROR_SLOTS:], ensure_ascii=False)
        _where = "id=? AND status IN ('dispatched','running')"
        _where_params: list = [task_id]
        if expect_started_at:
            _where += " AND started_at=?"
            _where_params.append(expect_started_at)

        def _side_effects(event_status: str) -> None:
            if _rejecting_rid:
                try:
                    release_busy_slot(_rejecting_rid, cursor=c)
                except Exception as _re:
                    log.warning(f"requeue_session_conflict: release slot {_rejecting_rid} "
                                f"failed: {_re}")
            try:
                _evt = c.execute("SELECT event_seq FROM agent_tasks WHERE id=?",
                                 (task_id,)).fetchone()
                if _evt and _evt[0]:
                    c.execute("UPDATE events SET status=? WHERE seq=? "
                              "AND status IN ('running','pending')", (event_status, _evt[0]))
            except Exception as _ee:
                log.warning(f"requeue_session_conflict: sync event {event_status} failed: {_ee}")

        if new_used >= SESSION_CONFLICT_MAX_RETRY:
            _rt_text = ("会话槽异常：worker 会话串行槽残留占位，任务被同一会话反复退回，"
                        f"连续 {new_used} 次回炉未解除，判定失败。")
            if _has_cnt:
                _set = ("status='failed', session_conflict_retry_count=?, result_text=?, "
                        "errors=?, completed_at=?")
                _set_params: list = [new_used, _rt_text, _entries_json, _now]
            else:
                _set = "status='failed', result_text=?, errors=?, completed_at=?"
                _set_params = [_rt_text, _entries_json, _now]
            cur = c.execute(f"UPDATE agent_tasks SET {_set} WHERE {_where}",
                            (*_set_params, *_where_params))
            ret = (getattr(cur, "rowcount", 0) or 0) > 0
            if ret:
                _side_effects("failed")
            _rt_db.commit()
            log.warning(f"SESSION_SLOT_CONFLICT_EXHAUSTED: task {task_id} rejected by "
                        f"engine {_rejecting_rid}, {new_used}/{SESSION_CONFLICT_MAX_RETRY}, "
                        f"failed as session-slot abnormal")
            return ret

        _set_parts = ["status='queued'", "started_at=NULL"]
        _set_params = []
        if _has_cnt:
            _set_parts.append("session_conflict_retry_count=?")
            _set_params.append(new_used)
        _set_parts.append("errors=?")
        _set_params.append(_entries_json)
        try:
            _par = c.execute(
                "SELECT pool_agent_type, pool_tag, pool_engine_ids, pool_engine_uids, agent_type "
                "FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        except Exception:
            _par = None
        _pool_agent_type = (_par[0] if _par else "") or ""
        _pool_tag = (_par[1] if _par else "") or ""
        _pool_ids_raw = (_par[2] if _par else "") or ""
        _pool_uids_raw = (_par[3] if _par else "") or ""
        _agent_type = (_par[4] if _par else "") or ""
        if _pool_agent_type and ((not cols) or ("pool_engine_ids" in cols)):
            _candidates = _conflict_engine_candidates(
                c, _rejecting_rid, _pool_ids_raw, _pool_uids_raw,
                (_pool_tag, _pool_agent_type, _agent_type, "all"))
            _set_parts.append("runtime_id=0")
            _set_parts.append("pool_engine_ids=?")
            _set_params.append(json.dumps(_candidates) if _candidates else "")
            if (not cols) or ("pool_engine_uids" in cols):
                _set_parts.append("pool_engine_uids=''")
            if (not cols) or ("pool_engine_source" in cols):
                _set_parts.append("pool_engine_source='degraded'")
        cur = c.execute("UPDATE agent_tasks SET " + ", ".join(_set_parts)
                        + f" WHERE {_where}", (*_set_params, *_where_params))
        ret = (getattr(cur, "rowcount", 0) or 0) > 0
        if ret:
            _side_effects("pending")
        _rt_db.commit()
        log.warning(f"claim conflict requeue: task {task_id} rejected by engine "
                    f"{_rejecting_rid}, session_conflict_retry_count={new_used}/"
                    f"{SESSION_CONFLICT_MAX_RETRY} (baseline not refreshed)")
        return ret


def _ensure_resume_checkpoint(task_id: str, task: dict, repo_key: str,
                              issue_id: str, agent_type: str) -> bool:
    """续跑前确保 checkpoint 交接块存在，下一轮 inject_resume 可读回进度。"""
    try:
        from src.domains.runtime.engine.checkpoint import load_handoff, record_handoff
        if not load_handoff(task_id):
            record_handoff(
                task_id, source_task_id=task_id,
                source_session_id=str(task.get("runtime_session_id") or ""),
                reason="service_requeue", repo_key=repo_key,
                issue_id=issue_id, agent_type=agent_type)
        return bool(load_handoff(task_id))
    except Exception as e:  # noqa: BLE001 - checkpoint 缺失不阻断工作区恢复
        log.debug(f"requeue workspace checkpoint ensure skipped task={task_id}: {e}")
        return False


def _resume_repo_token(repo_key: str) -> str:
    try:
        from src.kernel.repo import Repo
        return Repo(repo_key).bot_token or ""
    except Exception as e:  # noqa: BLE001 - 无凭据时由 rebuild 自行解析
        log.debug(f"requeue workspace token resolve skipped {repo_key}: {e}")
        return ""


def _requeue_workspace_lease(repogit, wt_dir: str, task_id: str,
                             agent_type: str) -> None:
    try:
        repogit.begin_workspace_lease(wt_dir, task_id=task_id, owner=agent_type)
    except Exception as e:  # noqa: BLE001 - 租约失败不阻断现场保留
        log.debug(f"requeue workspace lease re-arm skipped {wt_dir}: {e}")


def _restore_resume_workspace(task_id: str) -> dict:
    """Issue #7760：续跑回队前恢复上一轮未提交工作区与 checkpoint。

    - 工作区仍在：保留现场并重挂执行租约（防清理/巡检在排队窗口删除）；
    - 工作区已被终态清理：按归档证据（reset 归档或 workspace-*.patch）重建并
      回放未提交改动/未跟踪快照/未推送提交；无归档证据不重建；
    - restored 仅在归档改动真正回放成功时为 True。
    """
    out = {"ok": False, "preserved": False, "restored": False,
           "checkpoint": False, "reason": "", "workdir": ""}
    try:
        task = get_task(task_id) or {}
        if not task:
            out["reason"] = "task_missing"
            return out
        repo_key = str(task.get("repo_key") or "")
        agent_type = str(task.get("agent_type") or "")
        issue_id = str(task.get("issue_id") or "")
        cwd = str(task.get("cwd") or "")
        out["checkpoint"] = _ensure_resume_checkpoint(
            task_id, task, repo_key, issue_id, agent_type)
        from src.domains.runtime.engine import repogit
        if cwd and os.path.isdir(cwd):
            _requeue_workspace_lease(repogit, cwd, task_id, agent_type)
            out.update(ok=True, preserved=True, reason="worktree_present", workdir=cwd)
            return out
        if not (repo_key and agent_type):
            out["reason"] = "no_repo_or_agent"
            return out
        issue_num = repogit.issue_num_from(issue_id)
        if not issue_num:
            out["reason"] = "no_issue_number"
            return out
        pr_number, work_branch = "", ""
        env_extra = task.get("env_extra")
        if isinstance(env_extra, dict):
            pr_number = str(env_extra.get("PR_NUMBER") or "")
            work_branch = str(env_extra.get("GRAPE_WORK_BRANCH") or "")
        workdir = cwd or repogit.issue_dir_for(
            repo_key, agent_type, issue_num, pr_number=pr_number)
        if workdir and os.path.isdir(workdir):
            _requeue_workspace_lease(repogit, workdir, task_id, agent_type)
            out.update(ok=True, preserved=True,
                       reason="worktree_present", workdir=workdir)
            return out
        evidence = repogit.workspace_resume_archive_evidence(
            repo_key, issue_num, agent_type, task_id=task_id)
        if not evidence.get("has_archive"):
            out["reason"] = "no_archive"
            return out
        token = _resume_repo_token(repo_key)
        rebuilt = repogit.rebuild_issue_workspace(
            repo_key, agent_type, issue_num, pr_number=pr_number,
            task_id=task_id, work_branch=work_branch, token=token)
        if not rebuilt.get("ok"):
            out["reason"] = ("restore_failed:"
                             + str(rebuilt.get("error") or ""))[:200]
            return out
        wd = str(rebuilt.get("workdir") or "")
        replay = repogit.restore_workspace_archive_changes(
            wd, repo_key, issue_num, agent_type, task_id=task_id, token=token)
        replay_ok = bool(replay.get("ok"))
        reason = "restored_from_archive" if replay_ok else str(
            replay.get("reason") or "restore_incomplete")
        out.update(ok=True, restored=replay_ok, reason=reason[:200], workdir=wd)
        if not replay_ok:
            log.warning(f"requeue workspace restore incomplete task={task_id} "
                        f"workdir={wd} reason={reason}")
        return out
    except Exception as e:  # noqa: BLE001 - 恢复失败不阻断回队
        out["reason"] = f"restore_error:{e}"[:200]
        log.warning(f"requeue workspace restore failed task={task_id}: {e}")
        return out


def requeue_task(task_id, force: bool = False, expect_started_at: str | None = None,
                 resume_prompt: str | None = None,
                 resume_session_id: str | None = None,
                 resume_precheck=None,
                 queue_wait: str = "",
                 bump_attempts: bool = False,
                 clear_execution: bool = False,
                 errors_extra: "list | None" = None,
                 event_result: str | None = None,
                 session_conflict: bool = False):
    """将 dispatched/running 任务重置回 queued（客户端并发冲突跳过时回滚，避免任务悬空卡死）。

    见 seq#622 教训：客户端 _run_loop 因并发槽冲突 skip 任务后，服务端任务仍停留 dispatched，
    既不被执行也不重新排队 → 永久卡死。客户端冲突时应调本函数回滚。

    `force=True`（Issue #4449 容量预检排队）：跳过 #1071 活跃度守卫。守卫的前提是
    「任务仍在产出、回炉会打断活着的执行」；预检超限时 worker 尚未建箱、刚写的只有
    自己的 claim/预检日志，守卫会误拒回队（recycled=False）导致任务悬在 running。
    force 同时把 created_at 推到队尾，避免同一任务被立即重认领形成热循环。

    `queue_wait`（Issue #5400）：容量预检排队路径的原因码（如 ``sandbox_capacity_queue``）。
    该路径是「任务没跑过、只是没抢到 provider 槽位」，与真实 force-requeue（人工/重派）
    语义不同，故：
    - **不改写 created_at**——改写到队尾会让后建任务插队（#5400 现场失败形态），
      FIFO/唤醒序一律按任务原始 ``created_at``；
    - 不写 ``RECENT_FORCE_REQUEUE``（该标记只用于真实 force-requeue），改写
      ``RECENT_QUEUE_REQUEUE``（auto-fix 守卫同样识别，窗口语义不变）；
    - 计连续 throttle 次数，≥3 次进入停放退避（``sandbox_queue``），停止密集 claim。

    `expect_started_at`（Issue #4449 审查 Required-1）：代次乐观条件（= worker
    run_token = 认领时刻 `started_at`）。`client.requeue` 带 retries=4，响应丢失后的
    重试可能在任务已被重新 claim 后再次回队 → 把正在跑的新一轮打回 queued。
    传了该值即要求 `started_at` 未变，变了返回 False（不回队）。

    `resume_prompt` / `resume_session_id`（Issue #5425 缺交接续跑）：续跑载荷必须与
    回队 **同一条 UPDATE** 落库。分成「先回队、再写 prompt」两次提交时，另一进程
    worker 可在两次提交之间 claim 任务并读到旧 prompt（旧会话结束语），续跑退化成
    原任务重跑；同事务写死后，claim 只能看到已换好的 guidance。同时复位
    stream_ended/self_reported，让续跑轮按「新执行」重新自报与定案。

    `resume_precheck`（Issue #7760）：回队前终检回调（会话占用/交棒状态），在
    工作区恢复前与锁内 UPDATE 前各调用一次；返回 False 则中止回队。

    `bump_attempts` / `clear_execution`（Issue #6696 信号终止重派）：重派视作新一次
    执行，`attempts+1` 并清空上一轮 exit_code/result_text/stream_ended/self_reported，
    否则重派轮沿用旧结果且 attempts 不推进、重试上限失效。`errors_extra` 与回队同事务
    追加结构化条目（归因/判定），`event_result` 同步写入事件 result 说明重派原因。
    """
    _queue_wait = str(queue_wait or "").strip()
    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT runtime_id, status, started_at FROM agent_tasks WHERE id=?",
                  (task_id,))
        row = c.fetchone()
    if row and (row[1] or "") == "running" and not force and not session_conflict \
            and task_recently_active(task_id):
        log.info(f"requeue_task skipped: task {task_id} has recent task_messages activity "
                 f"(guard={TASK_ACTIVITY_GUARD_SECONDS}s)")
        return False
    if not row:
        return False
    if expect_started_at and str(row[2] or "") != str(expect_started_at):
        log.info(f"requeue_task skipped: task {task_id} execution changed "
                 f"(started_at {expect_started_at} -> {row[2]})")
        return False
    from src.domains.runtime.engine.takeover import (
        EXPECT_NO_GENERATION, terminate_for_requeue_safe)
    _exp_gen = EXPECT_NO_GENERATION if row[2] in (None, "") else row[2]
    if resume_precheck is not None and not resume_precheck():
        return False
    terminate_for_requeue_safe(task_id, reason="service_requeue", actor="service/requeue",
                               revoke_worker=False, expected_started_at=_exp_gen)
    if session_conflict:
        return _requeue_session_conflict(task_id, row, expect_started_at)
    if resume_prompt is not None or resume_session_id is not None:
        try:
            _restore_resume_workspace(task_id)
        except Exception as _rwe:  # noqa: BLE001 - 恢复失败不阻断回队
            log.warning(f"requeue_task: resume workspace restore failed task={task_id}: {_rwe}")
    with db_lock:
        if resume_precheck is not None and not resume_precheck():
            return False
        c = _rt_db.cursor()
        c.execute("SELECT runtime_id FROM agent_tasks WHERE id=?", (task_id,))
        _rt_row = c.fetchone()
        _qbs_sql, _qbs_param = _queued_baseline_set_fragment()
        _where = "id=? AND status IN ('dispatched','running')"
        _params: list = [task_id]
        if expect_started_at:
            _where += " AND started_at=?"
            _params.append(expect_started_at)
        _resume_sql, _resume_param = "", ()
        if resume_prompt is not None or resume_session_id is not None:
            _resume_sql = ", stream_ended=0, self_reported=0"
            _resume_param_list = []
            if resume_prompt is not None:
                _resume_sql += ", prompt=?"
                _resume_param_list.append(resume_prompt)
            if resume_session_id is not None:
                _resume_sql += ", runtime_session_id=?"
                _resume_param_list.append(resume_session_id)
            _resume_param = tuple(_resume_param_list)
        _reset_sql = ""
        if bump_attempts:
            _reset_sql += ", attempts=attempts+1"
        if clear_execution:
            _reset_sql += (", exit_code=NULL, result_text='', stream_ended=0, "
                           "self_reported=0")
        if force:
            if _queue_wait:
                c.execute("UPDATE agent_tasks SET status='queued', started_at=NULL"
                          + _reset_sql + _qbs_sql + _resume_sql + f" WHERE {_where}",
                          (*_qbs_param, *_resume_param, *_params))
            else:
                c.execute(f"UPDATE agent_tasks SET status='queued', started_at=NULL, created_at=?"
                          + _reset_sql + _qbs_sql + _resume_sql + f" WHERE {_where}",
                          (datetime.now(timezone.utc).isoformat(), *_qbs_param,
                           *_resume_param, *_params))
        else:
            c.execute(f"UPDATE agent_tasks SET status='queued', started_at=NULL"
                      + _reset_sql + _qbs_sql + _resume_sql + f" WHERE {_where}",
                      (*_qbs_param, *_resume_param, *_params))
        ret = c.rowcount > 0
        if ret and _rt_row and _rt_row[0]:
            release_busy_slot(_rt_row[0], cursor=c)
        if ret:
            try:
                c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
                _evt_seq = c.fetchone()
                if _evt_seq and _evt_seq[0]:
                    if event_result:
                        c.execute(
                            "UPDATE events SET status='pending', result=? "
                            "WHERE seq=? AND status IN ('running','pending')",
                            (event_result, _evt_seq[0]))
                    elif _queue_wait:
                        c.execute(
                            "UPDATE events SET status='pending', result=? "
                            "WHERE seq=? AND status IN ('running','pending')",
                            (f"容量不足排队中（任务在池中等待沙箱槽位）"
                             f" [queue_reason={_queue_wait}]", _evt_seq[0]))
                    else:
                        c.execute(
                            "UPDATE events SET status='pending' WHERE seq=? AND status IN ('running','pending')",
                            (_evt_seq[0],))
            except Exception as _e:
                log.warning(f"requeue_task: sync event pending failed for task {task_id}: {_e}")
        if ret and _queue_wait:
            try:
                _mark_requeue_guard(c, task_id, code=QUEUE_REQUEUE_CODE, reason=_queue_wait)
            except Exception as _ge:
                log.warning(f"requeue_task: mark queue guard failed for {task_id}: {_ge}")
            try:
                from src.domains.runtime.engine import sandbox_queue as _sq
                _thr = _sq.record_capacity_throttle(task_id, cursor=c)
                if _thr.get("parked"):
                    log.info(f"requeue_task: task {task_id} parked after "
                             f"{_thr.get('streak')} consecutive capacity throttles "
                             f"(until {_thr.get('parked_until')})")
            except Exception as _se:
                log.warning(f"requeue_task: queue throttle bookkeeping failed for {task_id}: {_se}")
        elif ret and force:
            try:
                _mark_requeue_guard(c, task_id)
            except Exception as _ge:
                log.warning(f"requeue_task: mark requeue guard failed for {task_id}: {_ge}")
        if ret and errors_extra:
            try:
                from src.domains.runtime.agents.failure_info import (
                    stamp_session_start_failures)
                from src.domains.runtime.engine.transient_retry import (
                    parse_task_errors, _prune_task_errors)
                _row = c.execute("SELECT errors FROM agent_tasks WHERE id=?",
                                 (task_id,)).fetchone()
                _entries = parse_task_errors(_row[0] if _row else None)
                for _e in stamp_session_start_failures(errors_extra, row[2]):
                    if _e not in _entries:
                        _entries.append(_e)
                c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                          (json.dumps(_prune_task_errors(_entries), ensure_ascii=False),
                           task_id))
            except Exception as _ee:
                log.warning(f"requeue_task: merge errors_extra failed for {task_id}: {_ee}")
        _rt_db.commit()
        return ret


def _mark_requeue_guard(cursor, task_id: str, code: str = "RECENT_FORCE_REQUEUE",
                        reason: str = "") -> None:
    from src.domains.runtime.engine.transient_retry import (
        parse_task_errors, _prune_task_errors)
    c = cursor
    row = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    entries = parse_task_errors(row[0] if row else None)
    kept = [e for e in entries
            if not (isinstance(e, dict) and e.get("error_code") == code)]
    entry = {
        "error_code": code,
        "until": (datetime.now(timezone.utc) + timedelta(seconds=max(1, int(os.environ.get("GRAPE_FORCE_REQUEUE_GUARD_S", "60"))))).isoformat(),
        "marked_at": datetime.now(timezone.utc).isoformat(),
    }
    if reason:
        entry["reason"] = reason
    kept.append(entry)
    c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
              (json.dumps(_prune_task_errors(kept), ensure_ascii=False), task_id))


def recently_force_requeued(task_id: str) -> bool:
    from src.domains.runtime.engine.sandbox_setup_retry import parse_task_errors
    try:
        with db_lock:
            c = _rt_db.cursor()
            row = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        for e in parse_task_errors(row[0] if row else None):
            if (isinstance(e, dict) and e.get("error_code") in _REQUEUE_GUARD_CODES):
                try:
                    until = datetime.fromisoformat(str(e.get("until") or ""))
                except (TypeError, ValueError):
                    continue
                if until.tzinfo is None:
                    until = until.replace(tzinfo=timezone.utc)
                return datetime.now(timezone.utc) < until
        return False
    except Exception as e:
        log.warning(f"recently_force_requeued check failed for {task_id}: {e}")
        return False


def peek_next_seq(task_id) -> int:
    with _rt_read_ctx() as c:
        c.execute("SELECT COALESCE(MAX(seq),0) FROM task_messages WHERE task_id=?", (task_id,))
        return (c.fetchone()[0] or 0) + 1


def report_messages(task_id, messages, seq_start: int | None = None, task: dict | None = None) -> dict | None:
    task = task or get_task(task_id)
    if not task:
        return
    from src.domains.runtime.engine.log_redaction import (
        log_redact_engine as _log_redact_engine,
        redact_message as _redact_message,
    )
    _redactor = _log_redact_engine([_get_task_token(task)])
    _messages = [_redact_message(m, _redactor) for m in (messages or [])]
    _esq_parts = [f"seq={task.get('event_seq') or '?'}"]
    _issue_id = (task.get("issue_id") or "").strip().lstrip("#")
    if _issue_id and _issue_id != "0":
        _esq_parts.append(f"issue:#{_issue_id}")
    _agent_type = task.get("agent_type") or ""
    if _agent_type:
        _esq_parts.append(f"agent:{_agent_type}")
    _repo_key = task.get("repo_key") or ""
    if _repo_key:
        _esq_parts.append(f"repo:{_repo_key}")
    _esq = "|".join(_esq_parts)
    for m in _messages:
        if not isinstance(m, dict):
            continue
        _t = m.get("type")
        if _t in ("step_start", "step_finish", "text", "reasoning", "tool_use", "error", "task:retry"):
            _d = m.get("data")
            log.info(f"[task {task_id}] [{_esq}] {_t}: {str(_d)[:120]}")
    if task.get("event_seq"):
        try:
            from src.api.event_archive import append_event_archive_log
            tokens = [_get_task_token(task)]
            hint = task.get("issue_id") or ""
            for m in _messages:
                if isinstance(m, dict):
                    append_event_archive_log(task["repo_key"], task["event_seq"],
                                             m.get("type", "log"), m, tokens=tokens,
                                             issue_num_hint=hint)
        except Exception as e:
            log.warning(f"report_messages archive failed: {e}")
    if task.get("event_seq"):
        try:
            _logs = [{"type": m.get("type", "log"),
                      "data": m.get("data"),
                      "ts": datetime.now(timezone.utc).isoformat()}
                     for m in _messages if isinstance(m, dict)]
            if _logs:
                from src.domains.runtime.event_store import append_event_agent_logs
                append_event_agent_logs(task["event_seq"], _logs)
        except Exception as e:
            log.warning(f"report_messages event_agent_logs append failed: {e}")
    _persistable = [m for m in _messages if isinstance(m, dict)]
    for _m in _persistable:
        _payload = _waf_blocked_placeholder(_m)
        if not _payload:
            continue
        try:
            from src.kernel.waf_blocked_metrics import record_waf_blocked
            record_waf_blocked(_payload.get("status", 418), "messages",
                               count=int(_payload.get("count") or 1), task_id=task_id)
        except Exception as e:
            log.warning(f"report_messages waf_blocked metric failed: {e}")
    _seq_messages: list[dict] = []
    _receipt: dict | None = None
    if _persistable:
        try:
            with _messages_write_db() as _mdb:
                c = _mdb.cursor()
                _seq_first = None
                _reserved = int(seq_start) if seq_start is not None else None
                for _off, m in enumerate(_persistable):
                    _t = m.get("type", "log")
                    _d = m.get("data")
                    tool, content, input_json, output, tool_call_id = _normalize_message(_t, _d)
                    _delivery_ctx = _git_delivery_tool_context(task_id, _t, _d)
                    tool, content, input_json, output, tool_call_id = _normalize_message(
                        _t, _d, _delivery_ctx)
                    # created_at 显式写 UTC ISO（时间本地化：MySQL 表默认 now() 为 CST 无时区，
                    # 双后端存储语义统一，读时 normalize_event_time 幂等）
                    _now = datetime.now(timezone.utc).isoformat()
                    _ok = False
                    _last_err = None
                    for _attempt in range(3):
                        try:
                            if _reserved is not None:
                                seq = _reserved + _off
                                c.execute(
                                    "INSERT INTO task_messages (task_id, seq, type, tool, content, input_json, output, tool_call_id, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                                    (task_id, seq, _t, tool, content, input_json, output, tool_call_id, _now))
                            else:
                                c.execute(
                                    "INSERT INTO task_messages (task_id, seq, type, tool, content, input_json, output, tool_call_id, created_at) "
                                    "SELECT ?, COALESCE(MAX(seq),0)+1, ?, ?, ?, ?, ?, ?, ? "
                                    "FROM task_messages WHERE task_id=?",
                                    (task_id, _t, tool, content, input_json, output, tool_call_id, _now, task_id))
                                _rid = getattr(c, "lastrowid", None)
                                if _rid:
                                    _sr = c.execute(
                                        "SELECT seq FROM task_messages WHERE id=?", (_rid,)).fetchone()
                                    seq = int(_sr[0]) if _sr else 0
                                else:
                                    _sr = c.execute(
                                        "SELECT COALESCE(MAX(seq),0) FROM task_messages WHERE task_id=?",
                                        (task_id,)).fetchone()
                                    seq = int((_sr[0] if _sr else 0) or 0)
                            _ok = True
                            break
                        except Exception as _ie:
                            _last_err = _ie
                            _reserved = None
                            if _attempt < 2:
                                time.sleep(0.01 * (2 ** _attempt))
                    if not _ok:
                        raise _last_err or RuntimeError("task_messages insert retries exhausted")
                    if _seq_first is None:
                        _seq_first = seq
                    _seq_messages.append({**m, "seq": seq})
                    seq += 1
                _mdb.commit()
                _receipt = {"count": len(_seq_messages), "seq_start": _seq_first,
                            "seq_end": _seq_messages[-1].get("seq")}
                if _seq_messages:
                    log.info(f"report_messages: task={task_id} persisted count={len(_seq_messages)} "
                             f"seq_range={_seq_first}..{_seq_messages[-1].get('seq')}")
        except Exception as e:
            try:
                _mdb_ref = locals().get("_mdb", _rt_db)
                _mdb_ref.rollback()
            except Exception as _swallow_e:
                log.warning(f"report_messages: swallowed exception: {_swallow_e}")
                _record_swallowed("service.report_messages")
            log.warning(f"report_messages task_messages insert failed: {e}")
            _receipt = {}
    try:
        from src.domains.runtime.engine.task_log_stream import fanout
        fanout(task_id, _seq_messages if _seq_messages else _messages)
    except Exception as e:
        log.warning(f"report_messages fanout failed: {e}")
    return _receipt


def _waf_blocked_placeholder(message: dict) -> dict | None:
    if not isinstance(message, dict) or message.get("type") != "log":
        return None
    data = message.get("data")
    if not isinstance(data, str) or "environment_blocked" not in data:
        return None
    try:
        payload = json.loads(data)
    except Exception:
        return None
    if not isinstance(payload, dict) or payload.get("error_kind") != "environment_blocked":
        return None
    return payload


def _looks_like_git_delivery_stderr(text: str) -> bool:
    """Heuristic: text looks like git push/fetch stderr rather than a normal tool result."""
    if not text:
        return False
    _t = str(text).strip().lower()
    return any(_m in _t for _m in (
        "error:", "fatal:", "warning:", "from ", "->", "branch ",
        "remote:", "counting objects", "compressing", "writing objects",
        "total ", "delta ", "unpacking", "already up to date",
        "fast-forward", "merge made", "conflict", "rejected"))


_GIT_DELIVERY_TOOL_TRACKERS_LOCK = threading.Lock()
from collections import OrderedDict as _OrderedDict_for_trackers
_GIT_DELIVERY_TOOL_TRACKERS: "_OrderedDict_for_trackers[str, dict[str, str]]" = _OrderedDict_for_trackers()
# 已定案（pending-values.md issue-7639）：env 驱动，env 未设=None=禁用+INFO 日志
# 1.来源=git delivery 工具调用追踪缓存边界  2.约束=防止进程内无界增长
# 3.影响=_git_delivery_tool_context 中 tracker 条目数  4.回退=env 未设=None=禁用
# 5.定案=纯 env 驱动，不设硬编码默认（同 1221-2 B2 终极配方）
import os as _os_for_delivery_bounds
from src.kernel.config import log as _log_for_delivery_bounds
_trackers_max_raw = _os_for_delivery_bounds.environ.get("GRAPE_GIT_DELIVERY_TRACKERS_LRU_MAX")
_GIT_DELIVERY_TRACKERS_LRU_MAX = int(_trackers_max_raw) if _trackers_max_raw else None  # env 未设=None=禁用
if _trackers_max_raw and _GIT_DELIVERY_TRACKERS_LRU_MAX == 0:
    _GIT_DELIVERY_TRACKERS_LRU_MAX = None  # 0=禁用 LRU eviction
if _GIT_DELIVERY_TRACKERS_LRU_MAX is None:
    _log_for_delivery_bounds.info("service: _GIT_DELIVERY_TRACKERS_LRU_MAX not set (env GRAPE_GIT_DELIVERY_TRACKERS_LRU_MAX); "
        "LRU eviction disabled until value is set; see docs/issue-7639/pending-values.md")
_call_ids_max_raw = _os_for_delivery_bounds.environ.get("GRAPE_GIT_DELIVERY_PER_TASK_CALL_IDS_MAX")
_GIT_DELIVERY_PER_TASK_CALL_IDS_MAX = int(_call_ids_max_raw) if _call_ids_max_raw else None  # env 未设=None=禁用
if _call_ids_max_raw and _GIT_DELIVERY_PER_TASK_CALL_IDS_MAX == 0:
    _GIT_DELIVERY_PER_TASK_CALL_IDS_MAX = None  # 0=禁用 per-task 上限
if _GIT_DELIVERY_PER_TASK_CALL_IDS_MAX is None:
    _log_for_delivery_bounds.info("service: _GIT_DELIVERY_PER_TASK_CALL_IDS_MAX not set (env GRAPE_GIT_DELIVERY_PER_TASK_CALL_IDS_MAX); "
        "per-task call_id limit disabled until value is set; see docs/issue-7639/pending-values.md")


def _git_delivery_tool_context(task_id: str, msg_type: str, data) -> dict:
    """Build delivery context for _normalize_message from a worker message.

    Tracks git push/fetch tool calls by tool_call_id so that the corresponding
    tool_result writes stderr to the output column (Issue #7639).
    """
    if not isinstance(data, dict):
        return {}
    tool = str(data.get("tool") or "")
    tool_call_id = str(data.get("tool_call_id") or "")
    if tool in ("git_push", "git_fetch", "push", "fetch"):
        return {"tool": tool, "push_fetch": True}
    # Track bash tool_use whose command contains git push/fetch
    if msg_type == "tool_use" and tool_call_id:
        _inp = data.get("input") or ""
        if isinstance(_inp, str):
            try:
                _inp = json.loads(_inp)
            except (json.JSONDecodeError, TypeError):
                pass
        _cmd = ""
        if isinstance(_inp, dict):
            _cmd = str(_inp.get("command") or "")
        elif isinstance(_inp, str):
            _cmd = _inp
        if _cmd:
            _cmd_lower = _cmd.strip().lower()
            _is_push = "git push" in _cmd_lower or _cmd_lower.startswith("push ")
            _is_fetch = "git fetch" in _cmd_lower or "git -c " in _cmd_lower and " fetch " in _cmd_lower
            if _is_push or _is_fetch:
                with _GIT_DELIVERY_TOOL_TRACKERS_LOCK:
                    _trackers = _GIT_DELIVERY_TOOL_TRACKERS.get(task_id)
                    if _trackers is None:
                        # New task bucket — evict oldest only if at cap (None=禁用)
                        if (_GIT_DELIVERY_TRACKERS_LRU_MAX is not None
                                and len(_GIT_DELIVERY_TOOL_TRACKERS) >= _GIT_DELIVERY_TRACKERS_LRU_MAX):
                            _oldest = next(iter(_GIT_DELIVERY_TOOL_TRACKERS))
                            _GIT_DELIVERY_TOOL_TRACKERS.pop(_oldest, None)
                        _trackers = _GIT_DELIVERY_TOOL_TRACKERS.setdefault(task_id, {})
                    else:
                        # Existing task — refresh LRU position (move to end = most recently used)
                        _GIT_DELIVERY_TOOL_TRACKERS.move_to_end(task_id)
                    # F1: enforce per-task call_id cap (None=不限制)；超限丢最旧
                    if (_GIT_DELIVERY_PER_TASK_CALL_IDS_MAX is not None
                            and len(_trackers) >= _GIT_DELIVERY_PER_TASK_CALL_IDS_MAX):
                        _oldest_cid = next(iter(_trackers))
                        _trackers.pop(_oldest_cid, None)
                    _trackers[tool_call_id] = "push" if _is_push else "fetch"
                return {"tool": tool, "push_fetch": True}
    # Look up tracked tool_call_id for tool_result; delete after use (F13+CS4-22)
    if msg_type == "tool_result" and tool_call_id:
        with _GIT_DELIVERY_TOOL_TRACKERS_LOCK:
            _trackers = _GIT_DELIVERY_TOOL_TRACKERS.get(task_id, {})
            if tool_call_id in _trackers:
                del _trackers[tool_call_id]  # 用完即删，防止无界增长
                if not _trackers:
                    _GIT_DELIVERY_TOOL_TRACKERS.pop(task_id, None)  # 清空则删 task 桶
                return {"tool": tool, "push_fetch": True}
    return {"tool": tool} if tool else {}


def _normalize_message(_t: str, _d, delivery_context: "dict | None" = None) -> tuple[str, str, str, str, str]:
    """worker 消息 → (tool, content, input_json, output, tool_call_id) 规范化。

    - tool_use: data 为 dict {tool, input, tool_call_id}（input 可能已是 JSON 字符串或 dict）
    - tool_finish: data 为 dict {text, tool, tool_call_id}
    - tool_result: data 为 dict/str 工具结果；push/fetch 结果进入 output 列
    - text/reasoning/step_*: data 为 str 或 {text/content}
    - tool_call_id（Issue #3819）：ACP toolCallId，实时 SSE 与持久化回源统一透传。
    """
    ctx = delivery_context or {}
    _push_fetch = bool(ctx.get("push_fetch"))
    # 已知工具且非 push/fetch 时不再用内容标记兜底：普通工具输出命中
    # `error: pathspec` / `does not match any` 等标记不应越界写入 output。
    _marker_fallback = _push_fetch or not ctx.get("tool")
    if isinstance(_d, dict):
        tool = str(_d.get("tool") or ctx.get("tool") or "")
        tool_call_id = str(_d.get("tool_call_id") or "")
        if _t == "tool_use":
            inp = _d.get("input") or {}
            if isinstance(inp, str):
                try:
                    json.loads(inp)
                    input_json = inp
                except Exception:
                    input_json = json.dumps({"raw": inp}, ensure_ascii=False)
            else:
                input_json = json.dumps(inp, ensure_ascii=False)
            return tool, "", input_json, "", tool_call_id
        content = str(_d.get("text") or _d.get("content") or "")
        output = ""
        if _t in ("tool_result", "tool_finish"):
            explicit = _d.get("stderr") or _d.get("output") or ""
            if explicit and (
                    _push_fetch
                    or (_marker_fallback
                        and _looks_like_git_delivery_stderr(str(explicit)))):
                output = str(explicit)
            elif content and (
                    _push_fetch
                    or (_marker_fallback and _t == "tool_result"
                        and _looks_like_git_delivery_stderr(content))):
                if _t == "tool_result" or not re.match(
                        r"^Tool .+ (completed|failed)$", content):
                    output = content
        return tool, content, "", output, tool_call_id
    content = str(_d or "")
    output = ""
    if _t in ("tool_result", "tool_finish") and content and (
            _push_fetch or (_marker_fallback
                            and _looks_like_git_delivery_stderr(content))):
        output = content
    tool = str(ctx.get("tool") or "") if _t in ("tool_result", "tool_finish") else ""
    return tool, content, "", output, ""


def list_task_messages(task_id, since: int = 0, limit: int = 5000) -> list[dict]:
    import json as _json
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT seq, type, tool, content, input_json, output, tool_call_id, created_at FROM task_messages "
                "WHERE task_id=? AND seq>? ORDER BY seq LIMIT ?",
                (task_id, since, limit))
            rows = c.fetchall()
    except Exception as e:
        log.warning(f"list_task_messages failed: {e}")
        return []
    out = []
    for r in rows:
        inp = {}
        try:
            inp = _json.loads(r[4] or "{}")
        except Exception:
            pass
        out.append({"seq": r[0], "type": r[1], "tool": r[2] or "",
                    "content": r[3] or "", "input": inp, "output": r[5] or "",
                    "tool_call_id": (r[6] if len(r) > 6 else "") or "",
                    "created_at": normalize_event_time(r[7] if len(r) > 7 else "")})
    return out


def list_task_messages_recent(task_id, limit: int = 200) -> list[dict]:
    import json as _json
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT seq, type, tool, content, input_json, output, tool_call_id, created_at FROM task_messages "
                "WHERE task_id=? ORDER BY seq DESC LIMIT ?",
                (task_id, limit))
            rows = list(reversed(c.fetchall()))
    except Exception as e:
        log.warning(f"list_task_messages_recent failed: {e}")
        return []
    out = []
    for r in rows:
        inp = {}
        try:
            inp = _json.loads(r[4] or "{}")
        except Exception:
            pass
        out.append({"seq": r[0], "type": r[1], "tool": r[2] or "",
                    "content": r[3] or "", "input": inp, "output": r[5] or "",
                    "tool_call_id": (r[6] if len(r) > 6 else "") or "",
                    "created_at": normalize_event_time(r[7] if len(r) > 7 else "")})
    return out


_WRITE_TOOL_EXACT = frozenset({"write", "write_file", "patch"})

_WROTE_FILES_CACHE: dict = {}
_WROTE_FILES_CACHE_MAX = 512


def _is_write_tool(tool: str) -> bool:
    t = (tool or "").strip().lower()
    return t in _WRITE_TOOL_EXACT or "write" in t or "patch" in t


def list_wrote_files(task_id) -> list[dict]:
    import json as _json
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT COALESCE(MAX(seq), 0) FROM task_messages WHERE task_id=?",
                      (task_id,))
            _max_seq = int(c.fetchone()[0] or 0)
            _hit = _WROTE_FILES_CACHE.get(str(task_id))
            if _hit and _hit[0] == _max_seq:
                return [dict(x) for x in _hit[1]]
            c.execute(
                "SELECT seq, tool, input_json, created_at FROM task_messages "
                "WHERE task_id=? AND type='tool_use' "
                "AND (LOWER(tool) LIKE '%write%' OR LOWER(tool) LIKE '%patch%') "
                "ORDER BY seq",
                (task_id,))
            rows = c.fetchall()
    except Exception as e:
        log.warning(f"list_wrote_files failed: {e}")
        return []
    out = []
    for seq, tool, input_json, created_at in rows:
        if not _is_write_tool(tool):
            continue
        try:
            inp = _json.loads(input_json or "{}")
        except Exception:
            continue
        if not isinstance(inp, dict):
            continue
        path = inp.get("path")
        if not isinstance(path, str) or not path:
            continue
        payload = inp.get("content")
        if not isinstance(payload, str):
            payload = inp.get("new_string")
        if not isinstance(payload, str):
            continue
        out.append({
            "path": path,
            "bytes": len(payload.encode("utf-8")),
            "tool": (tool or "").strip().lower(),
            "seq": seq,
            "first_seen_at": normalize_event_time(created_at or ""),
        })
    if len(_WROTE_FILES_CACHE) >= _WROTE_FILES_CACHE_MAX:
        _WROTE_FILES_CACHE.pop(next(iter(_WROTE_FILES_CACHE)), None)
    _WROTE_FILES_CACHE[str(task_id)] = (_max_seq, [dict(x) for x in out])
    return out


def report_progress(task_id, progress):
    task = get_task(task_id)
    if not task:
        return
    p = progress or {}
    with db_lock:
        c = _rt_db.cursor()
        c.execute("UPDATE agent_tasks SET result_text=? WHERE id=?", (str(p.get("msg", "")), task_id))
        _rt_db.commit()


def _detect_business_failure(agent_type, output, result_text):
    if agent_type != "sre":
        return False
    if not output:
        return False
    blob = output.get("conclusion", "") or ""
    if not blob:
        return False
    import re
    failure_patterns = [
        r"部署[了中于]{0,2}失败", r"部署[了中于]{0,2}中止", r"部署[了中于]{0,2}未成功",
        r"部署[了中于]{0,2}无法",
        r"无法购买", r"无法创建", r"无法部署",
        r"未完成.{0,4}认证", r"未实名", r"实名认证",
        r"凭证.{0,4}(?:不足|缺失|无效)",
        r"Ecs\\.0707", r"AccessDenied", r"auth.{0,8}fail",
        r"操作失败", r"执行失败",
        r"无法继续", r"中止\b",
    ]
    for pat in failure_patterns:
        if re.search(pat, blob, re.I):
            return True
    return False


def premature_end_marker() -> str:
    try:
        from src.domains.runtime.agents.hermes_acp import PREMATURE_END_MARKER as _pm
        return _pm
    except Exception:
        return "[PREMATURE_END_TURN]"


def _backfill_release_subissue_on_complete(task: dict | None, exit_code: int,
                                            result_text: str) -> None:
    if not task:
        return
    if (task.get("agent_type") or "") != "sre":
        return
    _issue_id = task.get("issue_id") or ""
    _issue_num = str(_issue_id).lstrip("#")
    if not is_native_issue_ident(_issue_num):
        return
    try:
        from src.domains.runtime.issues_center import _backfill_release_subissue_result
        _backfill_release_subissue_result(
            repo_key=task.get("repo_key") or "",
            issue_number=native_issue_number(_issue_num),
            exit_code=int(exit_code or 0),
            result_text=result_text or "")
    except Exception as _e:
        log.warning(f"_backfill_release_subissue_on_complete failed: {_e}")


_AGG_RECHECK_DEFAULT_DELAY = 60
_AGG_RECHECK_MAX_ROUNDS = 120
_AGG_NEXT_STEP_RE = re.compile(r"^a2a[-_:]?\s*([A-Za-z0-9_-]+)", re.IGNORECASE)


def _agg_recheck_delay() -> int:
    try:
        return max(0, int(os.environ.get("GRAPE_ORG_AGGREGATE_RECHECK_DELAY",
                                         str(_AGG_RECHECK_DEFAULT_DELAY))))
    except Exception:
        return _AGG_RECHECK_DEFAULT_DELAY


def _agg_recheck_max_rounds() -> int:
    try:
        return max(1, int(os.environ.get("GRAPE_ORG_AGGREGATE_MAX_ROUNDS",
                                         str(_AGG_RECHECK_MAX_ROUNDS))))
    except Exception:
        return _AGG_RECHECK_MAX_ROUNDS


def _start_timer(delay: int, fn, args: tuple):
    t = threading.Timer(delay, fn, args=args)
    t.daemon = True
    t.start()
    return t


def _aggregate_recheck_signal(transition: dict, output: dict | None,
                              result_text: str = "") -> bool:
    node = (transition or {}).get("node") or {}
    node_id = str(node.get("id") or "").strip().lower()
    skill = str(node.get("skill") or "").strip().lower()
    if node_id != "org_aggregate" and skill != "org-aggregate-cli":
        return False
    role = str(node.get("tag") or node.get("id") or "").strip().lower()
    data = output if isinstance(output, dict) else {}
    rem = data.get("remaining")
    if isinstance(rem, (list, tuple, dict)) and len(rem) > 0:
        return True
    if isinstance(rem, str) and rem.strip():
        return True
    nxt = str(data.get("next_step") or "").strip()
    m = _AGG_NEXT_STEP_RE.match(nxt)
    if m and m.group(1).strip().lower() in {role, node_id, "qa", "org_aggregate"}:
        return True
    blob = " ".join(str(data.get(k) or "") for k in ("conclusion", "issue_summary"))
    if not blob and result_text:
        blob = result_text
    if any(k in blob for k in ("仍有未终态", "未全部终态", "等待下一轮聚合",
                               "下一轮聚合", "remaining targets")):
        return True
    return False


def _aggregate_round(task: dict) -> int:
    seq = (task or {}).get("event_seq") or 0
    if not seq:
        return 0
    try:
        with db_lock:
            row = _rt_db.cursor().execute(
                "SELECT payload FROM events WHERE seq=?", (int(seq),)).fetchone()
        if not row:
            return 0
        payload = json.loads(row[0] or "{}")
        return int(payload.get("aggregate_round") or 0)
    except Exception:
        return 0


def _aggregate_dispatch_ref(task: dict) -> str:
    seq = (task or {}).get("event_seq") or 0
    if not seq:
        return ""
    try:
        with db_lock:
            row = _rt_db.cursor().execute(
                "SELECT payload FROM events WHERE seq=?", (int(seq),)).fetchone()
        if not row:
            return ""
        payload = json.loads(row[0] or "{}")
        return str(payload.get("dispatch_id") or "")
    except Exception:
        return ""


def _aggregate_event_payload(task: dict) -> dict:
    seq = (task or {}).get("event_seq") or 0
    if not seq:
        return {}
    try:
        with db_lock:
            row = _rt_db.cursor().execute(
                "SELECT payload FROM events WHERE seq=?", (int(seq),)).fetchone()
        if not row:
            return {}
        return json.loads(row[0] or "{}")
    except Exception:
        return {}


def _is_org_aggregate_attribution(transition: dict | None,
                                  payload: dict | None) -> bool:
    node = (transition or {}).get("node") or {}
    node_id = str(node.get("id") or "").strip().lower()
    tag = str(node.get("tag") or "").strip().lower()
    skill = str(node.get("skill") or "").strip().lower()
    if (node_id in {"org_aggregate", "org-aggregate"}
            or tag in {"org_aggregate", "org-aggregate"}
            or skill == "org-aggregate-cli"):
        return True
    data = payload if isinstance(payload, dict) else {}
    try:
        round_no = int(data.get("aggregate_round") or 0)
    except Exception:
        round_no = 0
    return bool(data.get("aggregate_recheck")) or round_no > 0


def _is_org_aggregate_recheck(payload: dict | None) -> bool:
    data = payload if isinstance(payload, dict) else {}
    if data.get("aggregate_recheck"):
        return True
    try:
        return int(data.get("aggregate_round") or 0) > 0
    except Exception:
        return False


def _finalize_org_aggregate_on_complete(task: dict,
                                        transition: dict | None = None) -> dict:
    payload = _aggregate_event_payload(task)
    if not _is_org_aggregate_attribution(transition, payload):
        log.debug(f"auto-advance: skip org aggregate finalize "
                  f"(non-aggregate task) issue={task.get('issue_id')}")
        return {"action": "not_org_aggregate"}
    if not _is_org_aggregate_recheck(payload):
        log.debug(f"auto-advance: skip org aggregate finalize "
                  f"(no aggregate batch) issue={task.get('issue_id')}")
        return {"action": "not_org_aggregate"}
    dispatch_id = _aggregate_dispatch_ref(task)
    if not dispatch_id:
        log.error(f"auto-advance: org aggregate finalize missing dispatch ref "
                  f"issue={task.get('issue_id')} event_seq={task.get('event_seq')}")
        return {"action": "skipped", "reason": "aggregate_dispatch_ref_missing"}
    from src.domains.mgmt import public as _mgmt_dispatch

    snap = _mgmt_dispatch.get_org_dispatch_snapshot(dispatch_id)
    if not snap:
        return {"action": "skipped", "reason": "dispatch_snapshot_missing"}
    status = str(snap.get("status") or "")
    if status not in _mgmt_dispatch.org_dispatch_terminal_statuses():
        log.info(f"auto-advance: org aggregate dispatch={dispatch_id} status={status} "
                 f"not terminal, skip finalize")
        return {"action": "skipped", "reason": "dispatch_not_terminal"}
    from src.domains.runtime.issues_center import finalize_org_issue_aggregation

    return finalize_org_issue_aggregation(snap, snap.get("targets") or [], status) or {}


def _schedule_aggregate_recheck(task: dict, transition: dict, scene_id: str,
                                round_no: int) -> bool:
    delay = _agg_recheck_delay()
    node = transition.get("node") or {}
    role = str(node.get("tag") or node.get("id") or task.get("agent_type") or "")
    recheck_transition = {
        "node": node,
        "next_node": node,
        "next_id": node.get("id"),
        "next_role": role,
        "terminal": True,
        "handoff": "complete",
    }
    try:
        seq = _create_auto_advance_a2a(
            task, role, scene_id, recheck_transition,
            idem_suffix=f"recheck:{round_no}",
            payload_extra={"aggregate_round": int(round_no),
                           "aggregate_recheck": True,
                           "dispatch_id": _aggregate_dispatch_ref(task),
                           "dispatch_revision": int(
                               (task or {}).get("dispatch_revision") or 1)},
            defer=delay)
    except Exception as e:
        log.warning(f"auto-advance: persist aggregate recheck failed "
                    f"issue={task.get('issue_id')}: {e}")
        return False
    if seq < 0:
        seq = -seq
    if not seq:
        log.warning(f"auto-advance: persist aggregate recheck returned 0 "
                    f"issue={task.get('issue_id')} round={round_no}")
        return False
    try:
        _start_timer(delay, _run_aggregate_recheck,
                     (dict(task), dict(transition), scene_id, int(round_no), int(seq)))
    except Exception as e:
        log.warning(f"auto-advance: aggregate recheck timer failed "
                    f"(persisted event will recover) issue={task.get('issue_id')}: {e}")
    log.info(f"auto-advance: org aggregate recheck persisted, "
             f"issue={task.get('issue_id')} round={round_no} seq={seq} delay={delay}s")
    return True


def _run_aggregate_recheck(task: dict, transition: dict, scene_id: str,
                           round_no: int, seq: int = 0) -> None:
    from src.api.session_store import get_issue_stage

    repo_key = task.get("repo_key") or ""
    issue_id = task.get("issue_id") or ""
    agent_type = task.get("agent_type") or ""
    try:
        st = get_issue_stage(repo_key, issue_id) or {}
        if (st.get("stage") or "") != agent_type:
            log.info(f"auto-advance(recheck): skip issue={issue_id} "
                     f"(stage='{st.get('stage')}', task_agent='{agent_type}')")
            return
        try:
            from src.api.patrol import issue_terminal
            status = (issue_terminal(repo_key, issue_id) or "").lower()
            if status:
                log.info(f"auto-advance(recheck): skip issue={issue_id} status={status}")
                return
        except Exception as _swallow_e:
            log.warning(f"_run_aggregate_recheck: swallowed exception: {_swallow_e}")
            _record_swallowed("service._run_aggregate_recheck")
        from src.domains.runtime.pipeline.event_pipeline import dispatch_delayed_recheck
        dispatched = dispatch_delayed_recheck(int(seq)) if seq else False
        log.info(f"auto-advance(recheck): issue={issue_id} round={round_no} "
                 f"seq={seq} dispatched={dispatched}")
    except Exception as e:
        log.warning(f"auto-advance(recheck) failed issue={issue_id} "
                    f"round={round_no}: {e}")


def _node_declares_auto_advance(node: dict) -> bool:
    if not isinstance(node, dict):
        return False
    raw = node.get("auto_advance")
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    return str(raw or "").strip().lower() in ("1", "true", "yes", "on")


def _auto_advance_after_complete(task: dict, output: dict | None = None,
                                 result_text: str = "", idem_suffix: str = "",
                                 retry_attempt: int = 0) -> dict:
    from src.domains.runtime.engine.result_validity import (
        has_completion_write_error_signal)
    if ((task or {}).get("post_error")
            or has_completion_write_error_signal(
                failure_category=(task or {}).get("failure_category") or "",
                result_text=result_text or "")):
        log.info(f"auto-advance: skip issue={(task or {}).get('issue_id')} "
                 f"agent={(task or {}).get('agent_type')} (completion write error)")
        return {"action": "none", "reason": "completion_write_error"}
    repo_key = (task or {}).get("repo_key") or ""
    issue_id = (task or {}).get("issue_id") or ""
    agent_type = (task or {}).get("agent_type") or ""
    _next_role = ""
    if not repo_key or not issue_id or not agent_type:
        return {"action": "none", "reason": "missing_task_context"}
    try:
        from src.domains.mgmt.public import get_pipeline_transition, node_waits_for_dispatch
        from src.api.session_store import get_issue_scene, get_issue_stage, set_issue_stage

        _st = get_issue_stage(repo_key, issue_id) or {}
        _current_stage = (_st or {}).get("stage", "")
        if _current_stage != agent_type:
            log.info(f"auto-advance: skip issue={issue_id} agent={agent_type} "
                     f"(stage already '{_current_stage}')")
            return {"action": "none", "reason": "stage_already_advanced",
                    "stage": _current_stage}
        from src.domains.runtime.task_verdict import (
            blocking_verdict_of, declare_issue_blocked, structured_of_result_text)
        _out_data = output if isinstance(output, dict) else structured_of_result_text(result_text)
        _blocking = blocking_verdict_of(_out_data)
        if _blocking:
            _decl = declare_issue_blocked(task, _blocking) or {}
            log.info(f"auto-advance: blocked issue={issue_id} agent={agent_type} "
                     f"verdict={_blocking.get('verdict')} "
                     f"declared={bool(_decl.get('declared'))} "
                     f"reason={_decl.get('reason') or 'ok'}")
            return {"action": "blocked", "verdict": _blocking.get("verdict"),
                    "blocked_reason": _blocking.get("blocked_reason"),
                    "resume_entry": _blocking.get("resume_entry"),
                    "declared": bool(_decl.get("declared")),
                    "issue_status": _decl.get("status") or ""}
        _scene_tuple = get_issue_scene(repo_key, issue_id)
        _scene_id = ((_scene_tuple[0] if _scene_tuple else "") or "default")
        _transition = get_pipeline_transition(_scene_id, agent_type, repo_key=repo_key)
        if not _transition:
            log.info(f"auto-advance: node '{agent_type}' not found in scene '{_scene_id}'")
            return {"action": "none", "reason": "node_not_found", "scene_id": _scene_id}
        if _transition.get("terminal"):
            _round = _aggregate_round(task) + 1
            _max_rounds = _agg_recheck_max_rounds()
            if _aggregate_recheck_signal(_transition, output, result_text):
                if _round <= _max_rounds and _schedule_aggregate_recheck(
                        task, _transition, _scene_id, _round):
                    return {"action": "recheck", "round": _round,
                            "scene_id": _scene_id}
                log.warning(f"auto-advance: aggregate recheck exhausted/failed "
                            f"issue={issue_id} round={_round} max={_max_rounds}")
            _final = {}
            try:
                _final = _finalize_org_aggregate_on_complete(task, _transition) or {}
            except Exception as e:
                log.warning(f"auto-advance: finalize org aggregate failed "
                            f"issue={issue_id}: {e}")
            _action = str(_final.get("action") or "")
            if _action == "not_org_aggregate":
                set_issue_stage(repo_key, issue_id, "pending_review", agent_type)
                return {"action": "pending_review", "scene_id": _scene_id}
            if _action == "pending":
                _next_round = _aggregate_round(task) + 1
                if _next_round <= _max_rounds and _schedule_aggregate_recheck(
                        task, _transition, _scene_id, _next_round):
                    return {"action": "recheck", "round": _next_round,
                            "scene_id": _scene_id}
                log.warning(f"auto-advance: aggregate finalize pending and recheck "
                            f"exhausted issue={issue_id} round={_next_round} "
                            f"max={_max_rounds}")
            elif _action == "finalized":
                if str(_final.get("issue_status") or "") == "pending_review":
                    set_issue_stage(repo_key, issue_id, "pending_review", agent_type)
                log.info(f"Last node {agent_type} finalized issue={issue_id} "
                         f"status={_final.get('issue_status') or ''}")
                return {"action": "finalized", "scene_id": _scene_id,
                        "issue_status": str(_final.get("issue_status") or "")}
            elif _action == "skipped":
                _reason = str(_final.get("reason") or "")
                if _reason == "aggregate_dispatch_ref_missing":
                    return {"action": "pending_finalize", "scene_id": _scene_id,
                            "reason": _reason}
                log.warning(f"auto-advance: org aggregate finalize skipped "
                            f"issue={issue_id} reason={_reason}")
                if _reason == "dispatch_not_terminal":
                    if _round <= _max_rounds and _schedule_aggregate_recheck(
                            task, _transition, _scene_id, _round):
                        return {"action": "recheck", "round": _round,
                                "scene_id": _scene_id}
                    return {"action": "pending_finalize", "scene_id": _scene_id,
                            "reason": _reason}
                set_issue_stage(repo_key, issue_id, "pending_review", agent_type)
                return {"action": "pending_review", "scene_id": _scene_id}
            return {"action": "pending_finalize", "scene_id": _scene_id}
        _cur_node = _transition.get("node") or {}
        _next_node = _transition.get("next_node") or {}
        _cur_id = str(_cur_node.get("id") or "")
        if node_waits_for_dispatch(_cur_node, _next_node):
            return {"action": "wait_for_dispatch", "node": _cur_id or "org_dispatch",
                    "scene_id": _scene_id}
        if not _node_declares_auto_advance(_transition.get("node") or {}):
            log.info(f"auto-advance: skip issue={issue_id} agent={agent_type} "
                     f"(node does not declare auto_advance)")
            return {"action": "none", "reason": "auto_advance_not_declared",
                    "scene_id": _scene_id,
                    "node": str((_transition.get("node") or {}).get("id") or "")}
        if _transition.get("handoff") != "a2a":
            return {"action": "none", "reason": "handoff_not_a2a",
                    "handoff": _transition.get("handoff") or ""}
        _next_role = _transition.get("next_role") or ""
        if not _next_role or _next_role == "done":
            return {"action": "none", "reason": "terminal_next"}
        _seq = _create_auto_advance_a2a(task, _next_role, _scene_id, _transition,
                                        idem_suffix=idem_suffix)
        if not _seq:
            if str(_next_role or "").strip() == "qa" and int(retry_attempt or 0) <= 0:
                try:
                    from src.domains.runtime.engine.qa_dispatch_recovery import (
                        handle_qa_dispatch_failure,
                    )
                    handle_qa_dispatch_failure(
                        task, "dispatch_failed", next_role=_next_role,
                        result_text=result_text or "")
                except Exception as _qde:
                    log.warning(f"auto-advance: qa dispatch recovery failed "
                                f"issue={issue_id}: {_qde}")
            return {"action": "none", "reason": "dispatch_failed",
                    "next_role": _next_role, "scene_id": _scene_id}
        return {"action": "a2a", "next_role": _next_role, "seq": _seq,
                "scene_id": _scene_id}
    except Exception as e:
        log.warning(f"auto-advance failed issue={issue_id} agent={agent_type}: {e}")
        _exc_next = str(_next_role or "").strip() or "qa"
        if (str(agent_type or "").strip() == "coding"
                and _exc_next == "qa"
                and int(retry_attempt or 0) <= 0):
            try:
                from src.domains.runtime.engine.qa_dispatch_recovery import (
                    handle_qa_dispatch_failure,
                )
                handle_qa_dispatch_failure(
                    task, f"error: {e}", next_role=_exc_next,
                    result_text=result_text or "")
            except Exception as _qde:
                log.warning(f"auto-advance: qa dispatch recovery failed "
                            f"issue={issue_id}: {_qde}")
        return {"action": "none", "reason": f"error: {e}"}


def run_auto_advance_hook(task_id: str, repo_key: str, issue_id: str,
                          agent_type: str, event_seq: int,
                          result_text: str = "", idem_suffix: str = "",
                          retry_attempt: int = 0,
                          failure_category: str = "") -> dict:
    from src.domains.runtime.event_store import parse_agent_output_json

    task = {"id": task_id or "", "repo_key": repo_key, "issue_id": issue_id,
            "agent_type": agent_type, "event_seq": event_seq or 0}
    if failure_category:
        task["failure_category"] = failure_category
    return _auto_advance_after_complete(
        task, output=parse_agent_output_json(result_text or ""),
        result_text=result_text or "", idem_suffix=idem_suffix,
        retry_attempt=retry_attempt)


def _create_auto_advance_a2a(task: dict, next_role: str, scene_id: str,
                             transition: dict, idem_suffix: str = "",
                             payload_extra: dict | None = None,
                             defer: int = 0,
                             dedup_round: bool = False,
                             round_report: dict | None = None) -> int:
    from src.domains.runtime.event_store import append_event
    from src.api.session_store import set_issue_stage
    from src.kernel.repo_key import from_repo_key

    repo_key = task.get("repo_key") or ""
    issue_id = task.get("issue_id") or ""
    issue_number = str(issue_id).lstrip("#")
    if not issue_number.isdigit():
        return 0
    repository = from_repo_key(repo_key) or (task.get("account") or "")
    account = task.get("account") or repository
    _title = ""
    try:
        from src.domains.runtime.issues_center import _get_issue_title
        _title = _get_issue_title(repo_key, int(issue_number)) or ""
    except Exception:
        _title = ""
    _title = _title or f"A2A: {next_role}"
    _node = transition.get("node") or {}
    _next_node = transition.get("next_node") or {}
    _next_skill = str(_next_node.get("skill") or "")
    _context = (
        f"流水线自动推进：{_node.get('id') or task.get('agent_type')} 已完成，"
        f"按场景 next/handoff 交由 {_next_node.get('id') or next_role}"
    )
    _payload = {
        "repository": repository,
        "account": account,
        "issue_number": issue_number,
        "pr_number": task.get("pr_number") or "",
        "context": _context[:500],
        "auto_advance": True,
        "ref_seq": int(task.get("event_seq") or 0),
        "stage_guard": {"from": str(task.get("agent_type") or "").strip(),
                        "to": str(next_role or "").strip()},
    }
    if payload_extra:
        _payload.update(payload_extra)
    if str(next_role or "").strip() == "qa" and str(_payload.get("pr_number") or "").strip():
        try:
            from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
                persist_review_head,
            )
            _payload = persist_review_head(repo_key, _payload.get("pr_number"), _payload)
        except Exception as _rh_ex:
            log.warning(f"auto-advance: persist qa review head failed "
                        f"issue={issue_id}: {_rh_ex}")
    _evt = {
        "type": "a2a_event", "repository": repository, "account": account,
        "issue_id": issue_id, "issue_number": issue_number,
        "payload": _payload, "_a2a_context": _context,
    }
    if defer and defer > 0:
        _not_before = (datetime.now(timezone.utc)
                       + timedelta(seconds=int(defer))).isoformat()
        _payload["_not_before"] = _not_before
        _dispatch_evt = {
            "type": "a2a_event", "repository": repository, "account": account,
            "issue_id": issue_id, "issue_number": issue_number,
            "payload": {k: v for k, v in _payload.items() if k != "_a2a_queue"},
            "_a2a_context": _context,
        }
        _payload["_a2a_queue"] = {
            "existing_seq": 0,
            "dispatch": {
                "skill_name": _next_skill,
                "skill_id": int(_next_node.get("skill_id") or 0),
                "skill_path": str(_next_node.get("skill_path") or ""),
                "runtime_id": 0,
                "backend": "",
                "evt": _dispatch_evt,
            },
        }
    _task_key = task.get("id") or task.get("task_id") or task.get("event_seq") or ""
    _idem = f"auto:{_task_key}:{next_role}"
    if idem_suffix:
        _idem += f":{idem_suffix}"
    _idem = _idem[:128]
    _seq = append_event(
        repo_key=repo_key, event_type="a2a_event", title=_title,
        issue_id=issue_id, source="a2a", agent_type=next_role, actor="",
        summary=f"A2A: → {next_role} (auto)", payload=_payload,
        status="queued" if defer and defer > 0 else "running",
        idempotency_key=_idem,
        skill=_next_skill,
    )
    if _seq <= 0:
        log.info(f"auto-advance: append_event skipped/failed issue={issue_id} "
                 f"next={next_role} seq={_seq}")
        return _seq
    if defer and defer > 0:
        log.info(f"auto-advance: deferred recheck event persisted issue={issue_id} "
                 f"next={next_role} seq={_seq} delay={defer}s")
        return _seq
    try:
        from src.domains.runtime.a2a_dispatch import run_a2a_dispatch
        _res = run_a2a_dispatch(
            repo_key, _seq, next_role, _evt,
            skill_name=_next_skill,
            skill_id=int(_next_node.get("skill_id") or 0),
            skill_path=str(_next_node.get("skill_path") or ""),
            issue_number=issue_number, repository=repository,
            ref_seq=int(task.get("event_seq") or 0),
            allow_queue=False,
        )
    except Exception as e:
        log.warning(f"auto-advance dispatch failed issue={issue_id} seq={_seq}: {e}")
        try:
            from src.domains.runtime.pipeline.event_pipeline import _fail_event
            _fail_event(_seq, f"自动推进派发异常（target={next_role}）：{str(e)[:150]}")
        except Exception as _fe:
            log.warning(f"auto-advance fail_event failed seq={_seq}: {_fe}")
        return 0
    if (isinstance(_res, dict) and _res.get("status") == "queued"
            and int(_res.get("seq") or 0) == int(_seq)):
        log.info(f"auto-advance: dispatch queued issue={issue_id} "
                 f"next={next_role} seq={_seq} (rate limited; defer stage advance)")
        return _seq
    if isinstance(_res, dict) and _res.get("status") == "skipped":
        log.info(f"auto-advance: dispatch skipped issue={issue_id} "
                 f"next={next_role} seq={_seq} reason={_res.get('skipped') or ''}")
        return _seq
    _ok = (isinstance(_res, dict) and _res.get("status") == "ok"
           and int(_res.get("seq") or 0) == int(_seq))
    if not _ok:
        log.warning(f"auto-advance: dispatch not ok issue={issue_id} "
                    f"next={next_role} seq={_seq} result={_res}")
        try:
            from src.domains.runtime.pipeline.event_pipeline import _fail_event
            _err = (_res or {}).get("error") if isinstance(_res, dict) else ""
            _fail_event(_seq, f"自动推进派发失败（target={next_role}）：{str(_err or _res)[:150]}")
        except Exception as _fe:
            log.warning(f"auto-advance fail_event failed seq={_seq}: {_fe}")
        return 0
    if isinstance(_res, dict) and _res.get("async"):
        log.info(f"auto-advance: async dispatch accepted, defer stage advance "
                 f"issue={issue_id} {task.get('agent_type')}→{next_role} seq={_seq}")
        return _seq
    set_issue_stage(repo_key, issue_id, next_role, next_role, a2a_seq=_seq)
    log.info(f"auto-advance: dispatched issue={issue_id} {task.get('agent_type')}"
             f"→{next_role} seq={_seq} result={_res}")
    return _seq


def _auto_advance_async_enabled() -> bool:
    return os.environ.get("COMPLETE_A2A_ASYNC", "").strip().lower() in (
        "1", "true", "yes", "on")


def _run_auto_advance_after_complete(task: dict, output: dict | None,
                                     result_text: str) -> dict:
    try:
        _adv = _auto_advance_after_complete(task, output=output,
                                            result_text=result_text or "")
        if _adv.get("action") in ("a2a", "recheck"):
            log.info(f"complete_task: auto-advanced issue={task.get('issue_id')} "
                     f"agent={task.get('agent_type')} action={_adv.get('action')} "
                     f"next={_adv.get('next_role')} round={_adv.get('round')} "
                     f"seq={_adv.get('seq')}")
        return _adv
    except Exception as _e:
        log.warning(f"complete_task: auto-advance failed: {_e}")
        return {"action": "none", "reason": f"error: {_e}"}


def _schedule_auto_advance_after_complete(task: dict, output: dict | None,
                                          result_text: str):
    if _auto_advance_async_enabled():
        threading.Thread(
            target=_run_auto_advance_after_complete,
            args=(task, output, result_text or ""),
            name=f"auto-advance:{task.get('id') or task.get('event_seq') or '?'}",
            daemon=True,
        ).start()
        return None
    return _run_auto_advance_after_complete(task, output, result_text or "")


def _worker_failure_phrasing(task, result_text, result_show, exit_code):
    try:
        import json as _json_fp
        from src.domains.runtime.agents.failure_attribution import (
            build_failure_payload, failure_summary)
        from src.domains.runtime.agents import failure_phrasing as _fp
        _raw = []
        for _t in (result_text, result_show):
            if str(_t or "").strip():
                _raw.append(str(_t).strip()[:2000])
                break
        _stored = (task or {}).get("errors")
        if _stored:
            try:
                _parsed = _json_fp.loads(_stored) if isinstance(_stored, str) else _stored
                if isinstance(_parsed, list):
                    _raw.extend(_parsed)
                elif _parsed:
                    _raw.append(_parsed)
            except Exception:
                _raw.append(str(_stored))
        if not _raw:
            return result_show
        _payload = build_failure_payload(_raw, exit_code)
        _user = failure_summary(_raw, exit_code, payload=dict(_payload))
        if _user and not str(result_show or "").strip():
            result_show = _user
        if _fp.is_new_phrasing_scope():
            log.warning(f"Task {(task or {}).get('id') or '-'} failure phrasing detail:\n"
                        f"{_fp.render_log(dict(_payload))}")
        _issue_id = (task or {}).get("issue_id") or ""
        _agent = (task or {}).get("agent_type") or ""
        if (_issue_id and _agent in ("issue", "coding", "qa", "sre")
                and _fp.needs_user_decision(_payload)):
            from src.domains.runtime.pipeline.event_pipeline import _issue_num_from
            from src.domains.runtime.issues_center import declare_issue_awaiting_input
            _num = _issue_num_from(_issue_id)
            if _num:
                _ap = _fp.awaiting_input_payload(dict(_payload))
                _aw = declare_issue_awaiting_input(
                    (task or {}).get("repo_key") or "", _num, _ap.get("questions", ""),
                    notify=True)
                log.info(f"Worker issue #{_num} awaiting_input declared "
                         f"changed={_aw.get('changed')} reason={_aw.get('reason') or 'ok'}")
    except Exception as _e:
        log.warning(f"worker failure phrasing failed: {_e}")
    return result_show


def _consume_fold_terminal_report(task: dict | None, status: str,
                                  result_text: str) -> dict:
    if not task or status != "completed":
        return {"status": "skipped:not_completed"}
    if (task.get("agent_type") or "") != "coding":
        return {"status": "skipped:not_coding"}
    try:
        from src.domains.runtime.event_store import parse_agent_output_json
        structured = parse_agent_output_json(result_text or "") or {}
    except Exception:
        structured = {}
    from src.domains.runtime.pr_issue_auto_close import consume_coding_fold_report
    return consume_coding_fold_report(
        task.get("repo_key") or "", task.get("issue_id") or "",
        result_text or "", structured)


def _has_termination_attribution(task_errors) -> bool:
    try:
        from src.domains.runtime.agents.termination_attribution import extract_attribution
        return bool(extract_attribution(task_errors))
    except Exception:
        return False


def _merge_engine_anomaly_summary(failure_info, task_errors):
    if not isinstance(failure_info, dict):
        return failure_info
    from src.domains.runtime.agents.failure_info import engine_failure_record
    last = engine_failure_record(task_errors)
    if not last:
        return failure_info
    if not failure_info.get("error_code"):
        failure_info["error_code"] = last.get("error_code")
    if failure_info.get("exit_code") is None and last.get("exit_code") is not None:
        failure_info["exit_code"] = last.get("exit_code")
    details = []
    if last.get("retry_outcome"):
        details.append(f"retry_outcome={last.get('retry_outcome')}")
    if last.get("side_effects"):
        details.append(f"side_effects={last.get('side_effects')}")
    if last.get("parsed_count") is not None:
        details.append(f"parsed_count={last.get('parsed_count')}")
    if last.get("termination_source"):
        details.append(f"termination_source={last.get('termination_source')}")
    if details:
        suffix = " | ".join(details)
        msg = str(failure_info.get("message") or "")
        if suffix not in msg:
            failure_info["message"] = f"{msg} | {suffix}" if msg else suffix
    return failure_info


_STAGE_STOP = object()

def _complete_task_leak_and_span(state):
    try:
        from src.kernel.auth_sdk.leak_guard import scan_task_output
        _leak_out = scan_task_output(state.result_text, session_key=str(state.task_id),
                                     source="task completion")
        if _leak_out.get("hits"):
            try:
                from src.domains.runtime.engine.auth_metrics import record_token_leak
                record_token_leak("revoked" if _leak_out.get("revoked") else "unverified")
            except Exception:
                pass
    except Exception as _lk:
        log.warning(f"complete_task: leak scan failed task={state.task_id}: {_lk}")
    try:
        from src.kernel.otel import start_task_span
        _fin_span, _ = start_task_span(f"task {state.task_id} finish", {
            "task_id": state.task_id, "exit_code": state.exit_code,
            "result_len": len(state.result_text or ""),
            "outcome": "completed",
        }, trace_context=(get_task(state.task_id) or {}).get("trace_context") or "")
        if _fin_span is not None:
            _fin_span.end()
    except Exception:
        pass


def _complete_task_load_and_guard(state):
    state.task = get_task(state.task_id)
    if state.task and state.task.get("status") != "running":
        try:
            from src.domains.runtime.handoff_guard import resume_pending

            if resume_pending(state.task):
                log.info(f"Task {state.task_id} awaits handoff resume (status={state.task.get('status')}), "
                         f"skip stale complete_task (result={(state.result_text or '')[:60]})")
                return _STAGE_STOP
        except Exception as _rp:
            log.debug(f"complete_task resume guard skipped task={state.task_id}: {_rp}")
    state.pm = premature_end_marker()
    state.premature = bool(state.pm) and state.pm in (state.result_text or "")
    state.sig_cause = ""
    state.sig_sandbox_id = ""
    if isinstance(state.exit_code, int) and state.exit_code < 0:
        from src.domains.runtime.agents.failure_info import (
            parse_term_cause, infer_term_cause)
        state.sig_cause = (parse_term_cause(state.result_text or "")
                      or infer_term_cause(state.exit_code, state.result_text or ""))
        if state.sig_cause in ("unknown_termination", "sandbox_evict"):
            _cur_sbx = ""
            try:
                from src.kernel.owner_db import db_pair as _dp_sbx
                _sdb, _slk = _dp_sbx("runtime")
                with _slk:
                    _sr = _sdb.cursor().execute(
                        "SELECT sandbox_id FROM grape_t_cloud_sandboxes WHERE task_id=? "
                        "ORDER BY last_refresh_at DESC LIMIT 1", (state.task_id,)).fetchone()
                _cur_sbx = str(_sr[0] or "") if _sr else ""
            except Exception as _se:
                _cur_sbx = ""
                log.debug(f"complete_task sandbox_id lookup skipped for {state.task_id}: {_se}")
            try:
                from src.domains.runtime.agents.sandbox.lifecycle_events import (
                    sandbox_eviction_evidence)
                _evidence = sandbox_eviction_evidence(
                    task_id=state.task_id, sandbox_id=_cur_sbx)
            except Exception as _ee:
                _evidence = None
                log.warning(f"complete_task sandbox eviction evidence lookup failed "
                            f"for {state.task_id}: {_ee}")
            if _evidence:
                state.sig_cause = "sandbox_evict"
                state.sig_sandbox_id = str(_evidence.get("sandbox_id") or "")
    state.output_structured = None
    if state.task and state.task.get("status") == TASK_BLOCKED:
        log.info(f"Task {state.task_id} already blocked, skip complete_task (late report cannot "
                 f"override blocked terminal; result={state.result_text[:60]})")
        return _STAGE_STOP
    if state.task and state.task.get("status") in ("failed", "cancelled", TASK_TIMEOUT_FAILED):
        from src.domains.runtime.event_store import parse_agent_output_json
        _output = parse_agent_output_json(state.result_text or "")
        if _output and _output.get("actions") and _output.get("conclusion"):
            log.info(f"Task {state.task_id} was {state.task.get('status')} but has structured output, "
                     f"overriding to completed (reason=cleanup_after_structured_output)")
        else:
            log.info(f"Task {state.task_id} already {state.task.get('status')}, skip complete_task (result={state.result_text[:60]})")
            return _STAGE_STOP


def _complete_task_evidence_and_verdict(state):
    state.dv_result = None
    try:
        from src.domains.runtime.event_store import parse_agent_output_json as _parse_out
        state.pre_output = _parse_out(state.result_text or "")
    except Exception:
        state.pre_output = None
    from src.domains.runtime.engine.completion_evidence import (
        has_structured_delivery as _has_structured_delivery)
    state.revive_to_success = bool(state.exit_code != 0 and _has_structured_delivery(state.pre_output))
    from src.domains.runtime.task_verdict import blocking_verdict_of
    state.blocking_verdict = blocking_verdict_of(state.pre_output)
    if state.blocking_verdict:
        state.exit_code = 1
        state.revive_to_success = False
    state.asb_reason = None
    try:
        from src.kernel.account_security import (
            detect_in_task_text, find_structured_error)
        if state.task and state.task.get("errors"):
            state.asb_reason = find_structured_error(state.task.get("errors"))
        if not state.asb_reason:
            state.asb_reason = detect_in_task_text(state.result_text or "")
        if state.asb_reason:
            state.exit_code = 1
            state.asb_reason.setdefault("at", datetime.now(timezone.utc).isoformat())
            log.warning(f"Task {state.task_id}: account security blocked upstream comment "
                        f"(code={state.asb_reason.get('error_code')}), forcing blocked terminal")
    except Exception as _asbe:
        state.asb_reason = None
        log.debug(f"complete_task: account security detect skipped task={state.task_id}: {_asbe}")
    state.handoff_status = ""
    if state.task:
        try:
            from src.domains.runtime.handoff_guard import (
                check_task_handoff, STATUS_OK as _HG_OK)
            _handoff = check_task_handoff(state.task) or {}
            if str(_handoff.get("status") or "") == _HG_OK:
                state.handoff_status = _HG_OK
                if _handoff.get("reused_seq"):
                    log.info(f"complete_task: handoff evidence reused "
                             f"task={state.task_id} "
                             f"reused_seq={_handoff.get('reused_seq')}")
        except Exception as _hge:
            log.debug(f"complete_task: handoff evidence check failed task={state.task_id}: {_hge}")
    state.completion_verdict = None
    state.completion_override = False
    if (state.exit_code > 0 and not state.revive_to_success and not state.asb_reason
            and not state.blocking_verdict
            and not _has_termination_attribution(state.task_errors)):
        from src.domains.runtime.engine.completion_evidence import (
            evaluate_completion_evidence, COMPLETE, PENDING_VERIFY)
        state.completion_verdict = evaluate_completion_evidence(
            structured_output=state.pre_output, result_text=state.result_text or "",
            error_frames=state.task_errors,
            handoff_status=state.handoff_status,
            agent_type=(state.task or {}).get("agent_type") or "")
        if state.completion_verdict["state"] in (COMPLETE, PENDING_VERIFY):
            state.completion_override = True
            state.exit_code = 0
            log.info(f"Task {state.task_id}: exit_code overridden by completion evidence "
                     f"state={state.completion_verdict['state']} "
                     f"evidence={state.completion_verdict.get('evidence')}")


def _complete_task_delivery_verify(state):
    if state.blocking_verdict:
        state.dv_result = None
        state.dv_failed = False
        state.dv_pending = False
        state.dv_entry = None
        state.wd_failed = False
        state.wd_result = None
        return
    if (state.task and (state.task.get("agent_type") or "") == "coding"
            and (state.exit_code == 0 or (state.revive_to_success and not state.asb_reason))):
        from src.domains.runtime.engine.delivery_verify import (
            is_a2a_entered, record_delivery_state, resolve_delivery_mode_for_task,
            verify_coding_delivery_safe)
        _dm = resolve_delivery_mode_for_task(state.task)
        state.dv_result = verify_coding_delivery_safe(
            state.task.get("repo_key") or "", state.task.get("issue_id") or "",
            "coding", state.task.get("skill") or "",
            is_a2a_entered(state.task.get("event_type")),
            delivery_mode=_dm.get("delivery_mode"),
            workdir=state.task.get("cwd") or "",
            since=state.task.get("started_at") or "")
        record_delivery_state(
            state.task.get("repo_key") or "", state.task.get("event_seq"),
            state.dv_result, _dm.get("delivery_mode_source") or "")
    from src.domains.runtime.engine.delivery_verify import is_delivery_unverified
    state.dv_failed = is_delivery_unverified(state.dv_result)
    from src.domains.runtime.engine.delivery_verify import is_delivery_pending
    state.dv_pending = is_delivery_pending(state.dv_result)
    state.dv_entry = None
    if state.dv_failed:
        state.exit_code = 1
        from src.domains.runtime.engine.delivery_verify import (
            delivery_unverified_error_entry)
        state.dv_entry = delivery_unverified_error_entry(
            state.dv_result, (state.task or {}).get("skill") or "")
        log.warning(f"Task {state.task_id}: coding delivery unverified "
                    f"(code={state.dv_result['code']}), overriding exit_code to 1")
    state.wd_failed = False
    state.wd_result = None
    if (isinstance(state.usage, dict) and state.usage.get("write_denied")
            and state.task and (state.task.get("agent_type") or "") == "coding"):
        from src.domains.runtime.engine.delivery_verify import (
            CODEARTS_WRITE_DENIED_CODE, codearts_write_denied_result)
        state.wd_result = codearts_write_denied_result()
        state.wd_failed = True
        state.exit_code = 1
        log.warning(f"Task {state.task_id}: codearts writes denied with zero output "
                    f"(code={CODEARTS_WRITE_DENIED_CODE}), overriding exit_code to 1")


def _complete_task_redispatch_and_provider(state):
    state.rv_result = None
    state.rv_outcome = ""
    state.rv_failed = False
    state.term_rd = None
    if state.blocking_verdict:
        return
    if state.task and not state.revive_to_success:
        try:
            from src.domains.runtime.engine import termination_redispatch as _trd
            state.term_rd = _trd.handle_task_failure(
                state.task_id, state.task, exit_code=state.exit_code,
                task_errors=state.task_errors, result_text=state.result_text)
            if state.term_rd and state.term_rd.get("action") in (
                    _trd.ACTION_REQUEUED, _trd.ACTION_ALREADY):
                log.info(f"Task {state.task_id}: termination redispatch "
                         f"{state.term_rd.get('action')}, skip terminal write (exit={state.exit_code})")
                return _STAGE_STOP
        except Exception as _tre:
            log.warning(f"complete_task: termination redispatch check failed "
                        f"for {state.task_id}: {_tre}")
            state.term_rd = None
    if (state.exit_code != 0 and not state.revive_to_success and state.task
            and not state.asb_reason and not state.dv_failed and not state.wd_failed):
        _pe = "not_backend"
        try:
            from src.domains.runtime.engine import backend_failover as _bf_pe
            _pe = _bf_pe.recover_provider_empty_on_complete(
                state.task_id, state.task, state.exit_code, state.task_errors)
        except Exception as _pe_err:
            log.warning(f"complete_task: provider empty recovery check failed "
                        f"for {state.task_id}: {_pe_err}")
        if _pe in ("requeued", "already_requeued"):
            log.info(f"Task {state.task_id}: provider empty response on complete path → "
                     f"{_pe}, skip terminal write (exit={state.exit_code})")
            return _STAGE_STOP


def _complete_task_result_validity_and_health(state):
    state.post_error = None
    _rid = int((state.task or {}).get("runtime_id") or 0)
    if state.task and state.exit_code == 0:
        _recovered = _recover_completion_write_error(
            state.result_text, runtime_id=_rid, task_id=state.task_id,
            pre_output=state.pre_output)
        state.post_error = _recovered["post_error"]
        state.result_text = _recovered["result_text"]
        state.pre_output = _recovered["pre_output"]

    from src.domains.runtime.engine.delivery_verify import is_a2a_entered as _rv_is_a2a
    if (state.task and state.exit_code == 0 and not state.dv_failed and not state.wd_failed
            and not state.asb_reason):
        from src.domains.runtime.engine.result_validity import (
            assess_result_validity, is_result_invalid)
        _rv_a2a = _rv_is_a2a(state.task.get("event_type"))
        _rv_agent = (state.task.get("agent_type") or "")
        _rv_delivery_confirmed = bool(
            state.dv_result and state.dv_result.get("delivered") and not state.dv_failed)
        _rv_skip_identity = (
            not _rv_a2a
            or _rv_delivery_confirmed
            or _rv_agent not in ("issue", "sre"))
        _rv_env = state.task.get("env_extra") if isinstance(state.task.get("env_extra"), dict) else {}
        state.rv_result = assess_result_validity(
            state.result_text or "", issue_id=state.task.get("issue_id") or "",
            pr_number=_rv_env.get("PR_NUMBER") or None,
            branch=_rv_env.get("GRAPE_WORK_BRANCH") or "",
            structured_output=state.pre_output,
            agent_type=_rv_agent,
            skip_identity=_rv_skip_identity,
            a2a_handoff_ok=bool(state.handoff_status))
        if is_result_invalid(state.rv_result):
            state.rv_outcome = state.rv_result.get("outcome") or ""
            state.rv_failed = True
            state.exit_code = 1
            log.warning(f"Task {state.task_id}: result validity rejected "
                        f"(outcome={state.rv_outcome} code={state.rv_result.get('code')}), "
                        f"overriding exit_code to 1")
    if (state.task and state.exit_code == 0 and not state.completion_override
            and not state.post_error):
        try:
            from src.domains.runtime.engine import backend_health as _bh_done
            _bh_done.note_task_success(int(state.task.get("runtime_id") or 0))
        except Exception as _bhe:
            log.debug(f"complete_task: backend success hook failed: {_bhe}")


def _complete_task_transient_retry(state):
    from src.domains.runtime.engine.delivery_verify import is_delivery_unverified
    from src.domains.runtime.engine.result_validity import OUTCOME_EMPTY
    _dv_transient = {}
    if state.blocking_verdict:
        return
    _empty_delivery = (
        state.rv_failed and state.rv_outcome == OUTCOME_EMPTY
        and not state.dv_failed and not state.wd_failed and not state.asb_reason)
    _empty_exit0 = (
        state.exit_code == 0 and not state.dv_failed and not state.wd_failed
        and not state.asb_reason and not (state.result_text or "").strip())
    _retry_exit_code = 0 if (_empty_delivery or _empty_exit0) else state.exit_code
    _should_retry = (
        (state.exit_code != 0 and not state.dv_failed and not state.wd_failed
         and not state.rv_failed)
        or _empty_delivery or _empty_exit0)
    if _should_retry:
        try:
            from src.domains.runtime.engine.transient_retry import retry_transient_task
            if retry_transient_task(state.task_id, _retry_exit_code, "",
                                    result_text=state.result_text or "",
                                    delivery_out=_dv_transient,
                                    error_frames=state.task_errors):
                log.info(f"Task {state.task_id}: transient failure scheduled for retry, "
                         f"skip terminal write (exit={state.exit_code})")
                return _STAGE_STOP
        except Exception as _e:
            log.warning(f"complete_task: transient retry check failed for {state.task_id}: {_e}")
        if is_delivery_unverified(_dv_transient):
            state.dv_result = _dv_transient
            state.dv_failed = True
            state.exit_code = 1
            log.warning(f"Task {state.task_id}: transient degrade blocked by delivery verify "
                        f"(code={state.dv_result.get('code')}), overriding exit_code to 1")


def _complete_task_event_archive(state):
    from src.domains.runtime.event_store import parse_agent_output_json, update_event_complete
    from src.api.event_archive import finalize_event_archive
    state.output = parse_agent_output_json(state.result_text or "")
    state.output_structured = state.output
    if (state.exit_code != 0 and state.output and state.output.get("actions")
            and state.output.get("conclusion") and not state.dv_failed and not state.wd_failed
            and not state.asb_reason and not state.rv_failed and not state.blocking_verdict):
        log.info(f"Task {state.task_id}: exit_code {state.exit_code} but has structured output, "
                 f"overriding to 0 (reason=cleanup_after_structured_output)")
        state.exit_code = 0
    if state.exit_code == 0 and _detect_business_failure(
            state.task.get("agent_type") or "", state.output, state.result_text):
        state.exit_code = 1
        log.info(f"Task {state.task_id}: business failure detected "
                 f"(agent={state.task.get('agent_type')}), overriding exit_code to 1")


    state.status = "completed" if state.exit_code == 0 else "failed"
    state.duration = None
    try:
        s = datetime.fromisoformat(state.task["started_at"]) if state.task.get("started_at") else None
        if s:
            state.duration = round((datetime.now(timezone.utc) - s).total_seconds(), 1)
    except Exception:
        pass
    finalize_event_archive(state.task["repo_key"], state.task["event_seq"], state.status,
                           state.exit_code, state.duration, state.output,
                           tokens=[_get_task_token(state.task)],
                           issue_num_hint=state.task.get("issue_id") or "")
    _conclusion = ""
    if state.output and state.output.get("conclusion"):
        _conclusion = state.output["conclusion"]
    state.result_show = _conclusion or (state.result_text or "")[:200]
    if state.blocking_verdict:
        _bv = state.blocking_verdict
        state.result_show = (
            f"blocked({_bv.get('verdict') or 'blocked'}): "
            f"{_bv.get('blocked_reason') or ''}"
            f" | resume_entry={_bv.get('resume_entry') or ''}")
    if state.asb_reason:
        from src.kernel.account_security import block_result_text
        state.result_show = block_result_text(
            state.asb_reason, state.task.get("event_seq"), state.result_show)
    if state.premature:
        state.result_show = f"⚠️ {state.pm} 疑似提前结束（未走到收尾）：{state.result_show}"
    if state.dv_failed:
        from src.domains.runtime.engine.delivery_verify import not_delivered_message
        state.result_show = f"{not_delivered_message(state.dv_result)}｜{state.result_show}"
    elif state.dv_pending:
        from src.domains.runtime.engine.delivery_verify import not_delivered_message
        state.result_show = f"{not_delivered_message(state.dv_result)}｜{state.result_show}"
    if state.wd_failed:
        from src.domains.runtime.engine.delivery_verify import (
            codearts_write_denied_message)
        state.result_show = f"{codearts_write_denied_message(state.wd_result)}｜{state.result_show}"
    if state.rv_failed:
        from src.domains.runtime.engine.result_validity import (
            result_validity_message)
        state.result_show = f"{result_validity_message(state.rv_result)}｜{state.result_show}"
    if state.status == "failed" and state.sig_cause:
        from src.domains.runtime.agents.failure_info import build_term_cause_text
        if not _conclusion and "cause=" not in (state.result_show or ""):
            _cause_text = build_term_cause_text(
                state.sig_cause, state.exit_code, sandbox_id=state.sig_sandbox_id,
                include_sandbox_id=True)
            state.result_show = (f"{_cause_text} | {state.result_show}"
                            if (state.result_show or "").strip() else _cause_text)
        if "sandbox_id=" not in (state.result_show or ""):
            _sid_show = state.sig_sandbox_id or "null"
            state.result_show = (f"{state.result_show} sandbox_id={_sid_show}"
                            if (state.result_show or "").strip()
                            else f"sandbox_id={_sid_show}")


def _complete_task_event_complete(state):
    from src.domains.runtime.event_store import update_event_complete
    _failure_info = None
    if state.completion_override and state.status == "completed":
        from src.domains.runtime.engine.completion_evidence import (
            completion_failure_info)
        _failure_info = completion_failure_info(state.completion_verdict)
    if state.status == "failed":
        _fail_error_class = ""
        _retry_rec = {}
        try:
            from src.domains.runtime.engine.transient_retry import (
                resolve_failure_retry_record)
            _retry_rec = resolve_failure_retry_record(
                _task_errors_json(state.task_id))
            _fail_error_class = _retry_rec.get("error_class") or ""
        except Exception as _fce:
            log.warning(f"complete_task: failure class lookup failed for {state.task_id}: {_fce}")
        state.result_show = _worker_failure_phrasing(
            state.task, state.result_text, state.result_show, state.exit_code)
        from src.domains.runtime.agents.failure_info import failure_info_for_exit
        if state.dv_failed and not state.dv_entry:
            from src.domains.runtime.engine.delivery_verify import (
                delivery_unverified_error_entry)
            state.dv_entry = delivery_unverified_error_entry(
                state.dv_result, (state.task or {}).get("skill") or "")
        _failure_info = failure_info_for_exit(
            [state.dv_entry] if state.dv_entry else None,
            state.result_text or state.result_show, state.exit_code,
            cause=state.sig_cause, error_frames=state.task_errors,
            error_class=_fail_error_class,
            sandbox_id=state.sig_sandbox_id or None)
        try:
            from src.domains.runtime.engine.transient_retry import attach_retry_context
            attach_retry_context(_failure_info, _retry_rec)
        except Exception as _rce:
            log.warning(f"complete_task: attach retry context failed for {state.task_id}: {_rce}")
        if state.dv_failed and isinstance(_failure_info, dict):
            from src.domains.runtime.agents.failure_info import (
                merge_delivery_unverified_failure_info)
            _failure_info = merge_delivery_unverified_failure_info(
                _failure_info, state.dv_result)
    if state.post_error and state.status == "completed":
        _failure_info = _merge_preserving_failure_info(
            _failure_info, _completion_post_error_failure_info(state.post_error))
    if state.dv_pending:
        from src.domains.runtime.engine.delivery_verify import (
            pending_recheck_failure_info)
        _failure_info = _merge_preserving_failure_info(
            _failure_info, pending_recheck_failure_info(state.dv_result))
    if state.asb_reason:
        from src.kernel.account_security import block_failure_info
        _failure_info = _merge_preserving_failure_info(
            _failure_info, block_failure_info(state.asb_reason, state.exit_code))
    _failure_info = _merge_engine_anomaly_summary(_failure_info, state.task_errors)
    if state.blocking_verdict:
        from src.domains.runtime.task_verdict import blocking_failure_info
        _failure_info = _merge_preserving_failure_info(
            _failure_info, blocking_failure_info(state.blocking_verdict))
    if isinstance(state.term_rd, dict) and state.term_rd.get("attribution"):
        from src.domains.runtime.agents.failure_info import apply_termination_attribution
        _failure_info = apply_termination_attribution(
            _failure_info, state.term_rd["attribution"])
    update_event_complete(state.task["event_seq"], state.status, exit_code=state.exit_code,
                          duration=state.duration,
                          completed_at=datetime.now(timezone.utc).isoformat(),
                          result=state.result_show,
                          structured_output=state.output or None,
                          failure_info=_failure_info,
                          revive_from_timeout_failed=(
                              state.revive_from_timeout_failed and state.status == "completed"),
                          task_id=state.task_id,
                          repo_key=state.task.get("repo_key") or "",
                          issue_id=state.task.get("issue_id") or "")
    if state.blocking_verdict:
        try:
            from src.domains.runtime.task_verdict import declare_issue_blocked
            _bd = declare_issue_blocked(state.task or {}, state.blocking_verdict)
            log.info(f"Task {state.task_id}: verdict blocked "
                     f"verdict={state.blocking_verdict.get('verdict')} "
                     f"issue_declared={bool(_bd.get('declared'))} "
                     f"reason={_bd.get('reason') or 'ok'}")
        except Exception as _bd_e:
            log.warning(f"Task {state.task_id}: declare blocked issue failed: {_bd_e}")
    if ((state.status == "completed" or state.blocking_verdict)
            and state.task.get("issue_id") and not state.post_error):
        try:
            _fold_rep = _consume_fold_terminal_report(state.task, state.status, state.result_text or "")
            state.fold_consumed = True
            if (_fold_rep or {}).get("status") not in (
                    "skipped:no_report", "skipped:not_completed", "skipped:not_coding"):
                log.info(f"Task {state.task_id}: fold-terminal report -> "
                         f"{(_fold_rep or {}).get('status')}")
        except Exception as _fold_e:
            log.warning(f"Task {state.task_id}: consume fold-terminal report failed: {_fold_e}")
        _dv_waiting = bool(state.dv_result and state.dv_result.get("waiting"))
        if (_dv_waiting and state.dv_result.get("handoff") == "pending-review"):
            try:
                from src.domains.runtime.issues_center import (
                    finalize_issue_to_pending_review)
                finalize_issue_to_pending_review(
                    state.task.get("repo_key") or "", state.task.get("issue_id") or "",
                    state.task.get("agent_type") or "", source="delivery_waiting")
            except Exception as _pe_w:
                log.warning(f"Task {state.task_id}: delivery pending-review handoff "
                            f"failed: {_pe_w}")
        if not _dv_waiting and not state.suppress_auto_advance:
            _schedule_auto_advance_after_complete(state.task, state.output, state.result_text or "")


def _complete_task_event_finalize(state):
    state.status = "completed" if state.exit_code == 0 else "failed"
    state.fold_consumed = False
    if state.task and state.task.get("event_seq"):
        try:
            _complete_task_event_archive(state)
            _complete_task_event_complete(state)
        except Exception as e:
            log.warning(f"complete_task finalize failed: {e}")


def _complete_task_fold_fallback(state):
    if not state.fold_consumed and not state.post_error:
        try:
            _fold_rep = _consume_fold_terminal_report(state.task, state.status, state.result_text or "")
            if (_fold_rep or {}).get("status") not in (
                    "skipped:no_report", "skipped:not_completed", "skipped:not_coding"):
                log.info(f"Task {state.task_id}: fold-terminal report -> "
                         f"{(_fold_rep or {}).get('status')}")
        except Exception as _fold_e:
            log.warning(f"Task {state.task_id}: consume fold-terminal report failed: {_fold_e}")


def _complete_task_build_errors(state):
    def _stored_task_errors():
        from src.domains.runtime.engine.sandbox_setup_retry import parse_task_errors
        return [e for e in parse_task_errors(_task_errors_json(state.task_id))
                if e not in (None, "", [])]

    _err_items = []
    if state.blocking_verdict:
        from src.domains.runtime.task_verdict import blocking_error_entry
        _err_items.append(blocking_error_entry(state.blocking_verdict))
    if state.completion_override and state.exit_code == 0:
        _err_items = _stored_task_errors()
        from src.domains.runtime.engine.completion_evidence import completion_error_entry
        _ce_entry = completion_error_entry(state.completion_verdict)
        if _ce_entry and _ce_entry not in _err_items:
            _err_items.append(_ce_entry)
    if state.asb_reason:
        _err_items.append(state.asb_reason)
    if state.premature:
        _err_items.append(
            f"{state.pm} 未检测到收尾记录（actions/conclusion），疑似提前结束；工作可能未完成")
    if state.post_error and state.exit_code == 0:
        if not _err_items:
            _err_items = _stored_task_errors()
        _err_items.append(_completion_post_error_error_entry(
            state.post_error, (state.task or {}).get("agent_type") or ""))
    if (isinstance(state.exit_code, int) and state.exit_code < 0 and state.sig_cause
            and not (state.output_structured and state.output_structured.get("actions")
                     and state.output_structured.get("conclusion"))):
        from src.domains.runtime.agents.failure_info import build_term_cause_text
        _err_items.insert(0, build_term_cause_text(
            state.sig_cause, state.exit_code, sandbox_id=state.sig_sandbox_id,
            include_sandbox_id=True))
    _term_extra = []
    try:
        from src.domains.runtime.agents.termination_attribution import (
            attribution_entry, extract_attribution)
        _term_attr = extract_attribution(state.task_errors)
        if not _term_attr and isinstance(state.term_rd, dict):
            _term_attr = state.term_rd.get("attribution")
        if _term_attr:
            _te = attribution_entry(_term_attr)
            if _te:
                _term_extra.append(_te)
    except Exception:
        pass
    if isinstance(state.term_rd, dict) and state.term_rd.get("entry"):
        _term_extra.append(state.term_rd["entry"])
    if _term_extra:
        _err_items = _term_extra + _err_items
    if state.dv_failed:
        from src.domains.runtime.engine.delivery_verify import delivery_unverified_error_entry
        _err_items.append(
            state.dv_entry or delivery_unverified_error_entry(
                state.dv_result, (state.task or {}).get("skill") or ""))
    elif state.dv_result and state.dv_result.get("pending_recheck"):
        from src.domains.runtime.engine.delivery_verify import pending_recheck_entry
        _err_items.append(pending_recheck_entry(
            state.dv_result, (state.task or {}).get("skill") or ""))
    if state.wd_failed:
        from src.domains.runtime.engine.delivery_verify import (
            codearts_write_denied_error_entry)
        _err_items.append(codearts_write_denied_error_entry(
            state.wd_result, (state.task or {}).get("skill") or ""))
    if state.rv_failed:
        from src.domains.runtime.engine.result_validity import (
            result_validity_error_entry)
        _err_items.append(result_validity_error_entry(
            state.rv_result, (state.task or {}).get("skill") or ""))
    state.err_kw = {}
    if _err_items:
        from src.domains.runtime.engine.transient_retry import _prune_task_errors
        _prior = _task_errors_json(state.task_id)
        _merged = _prior + [e for e in _err_items if e not in _prior]
        state.err_kw = {"errors": json.dumps(_prune_task_errors(_merged), ensure_ascii=False)}


def _complete_task_write_terminal(state):
    from src.domains.runtime.engine.result_validity import OUTCOME_BLOCKED
    _rv_blocked = state.rv_failed and state.rv_outcome == OUTCOME_BLOCKED
    _task_terminal_status = (
        TASK_BLOCKED if (state.asb_reason or _rv_blocked or state.blocking_verdict)
        else ("completed" if state.exit_code == 0 else "failed"))
    _category_kw = {}
    if state.post_error and state.exit_code == 0:
        from src.domains.runtime.engine.finish_reason_terms import (
            FINISH_COMPLETED_WITH_ERRORS)
        _category_kw["failure_category"] = FINISH_COMPLETED_WITH_ERRORS
    if state.rv_failed:
        from src.domains.runtime.engine.result_validity import (
            result_validity_demotion)
        _category_kw["failure_category"] = (
            result_validity_demotion(state.rv_result).get("failure_category") or "")
    update_task_status(state.task_id, _task_terminal_status,
                       exit_code=state.exit_code, result_text=state.result_text or "",
                       usage_json=json.dumps(state.usage or {}), **state.err_kw, **_category_kw)
    if _task_terminal_status == "completed" and state.task:
        try:
            from src.domains.runtime.handoff_guard import mark_handoff_recovered
            mark_handoff_recovered(state.task)
        except Exception as _hr:
            log.warning(f"complete_task: handoff recovered mark failed task={state.task_id}: {_hr}")
    if state.exit_code == 0 and not state.post_error and state.task:
        try:
            _reset_baseline_failure(state.task.get("issue_id"))
        except Exception as e:
            log.debug(f"complete_task: reset baseline failure chain skipped: {e}")
    _new_sid = (state.usage or {}).get("session_id") or ""
    _done_engine = (state.usage or {}).get("engine") or ""
    if _new_sid:
        try:
            from src.api.session_store import update_issue_session
            if state.task and state.task.get("issue_session_id"):
                update_issue_session(state.task["issue_session_id"], runtime_session_id=_new_sid,
                                     session_engine=_done_engine)
        except Exception as e:
            log.warning(f"complete_task update issue session failed: {e}")


def _complete_task_log_and_backfill(state):
    _t_agent = (state.task or {}).get("agent_type", "")
    _t_repo = (state.task or {}).get("repo_key", "")
    _t_skill = (state.task or {}).get("skill", "")
    _t_issue = (state.task or {}).get("issue_id", "")
    if state.exit_code == 0:
        log.info(f"Task completed: {state.task_id} agent={_t_agent} repo={_t_repo} issue={_t_issue or '-'} skill={_t_skill} exit={state.exit_code} outcome=completed")
    else:
        log.warning(f"Task ended (failed): {state.task_id} agent={_t_agent} repo={_t_repo} issue={_t_issue or '-'} skill={_t_skill} exit={state.exit_code} outcome=failed" + (f" cause={state.sig_cause}" if state.sig_cause else ""))
    if state.task and (state.task.get("agent_type") or "") == "sre" and state.task.get("issue_id"):
        try:
            _backfill_release_subissue_on_complete(state.task, state.exit_code, state.result_text or "")
        except Exception as _se:
            log.warning(f"complete_task production_release backfill failed: {_se}")


def _complete_task_post_hooks(state):
    if (state.exit_code == 0 or state.asb_reason) and state.task and state.task.get("issue_id"):
        try:
            from src.domains.runtime.pipeline.event_pipeline import (
                _post_result_to_issue, _issue_num_from,
                _sync_issue_comments_to_conversation,
                _post_subtask_completion_to_parent, _post_all_subtasks_done,
            )
            from src.kernel.repo_key import from_repo_key
            _issue_id = state.task["issue_id"]
            _issue_num = _issue_num_from(_issue_id)
            _repo = from_repo_key(state.task["repo_key"]) or state.task.get("account") or ""
            _token = _get_task_token(state.task)
            _agent_type = state.task.get("agent_type") or ""
            _repo_key = state.task["repo_key"]
            _result_text = state.result_text or ""
            _post_text = _result_text
            if state.asb_reason:
                _concl = ""
                try:
                    from src.domains.runtime.event_store import parse_agent_output_json as _parse_asb_out
                    _concl = ((_parse_asb_out(_result_text) or {}).get("conclusion") or "")
                except Exception:
                    _concl = ""
                from src.kernel.account_security import block_post_text
                _post_text = block_post_text(state.asb_reason, _concl or _result_text)
            if (_agent_type == "issue" and not state.asb_reason
                    and not state.post_error and not state.blocking_verdict):
                try:
                    from src.api.session_store import is_subtask_mode_enabled, set_issue_stage
                    if is_subtask_mode_enabled(_repo_key, _issue_id):
                        set_issue_stage(_repo_key, _issue_id, "pending_review", "issue")
                        log.info(f"Multi-task mode: parent issue {_issue_id} stage=done (subtasks will trigger independently)")
                except Exception as _se:
                    log.warning(f"complete_task multi-task stage=done failed: {_se}")
            if _issue_num and _repo_key:
                try:
                    from src.kernel.token_resolver import TokenResolver, create_action_handler
                    from src.domains.mgmt.public import create_provider_from_repo_key
                    _p = create_provider_from_repo_key(_repo_key)
                    _r = TokenResolver(_p).resolve_config_level(_repo_key)
                    _r.issue_id = _issue_id
                    _h = create_action_handler(_r)
                    if _h:
                        _h.post_issue_comment(_repo_key, _issue_num, _post_text or "任务已完成。", _r, _agent_type)
                    elif _token:
                        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_issue
                        _post_result_to_issue(_repo, _issue_num, _post_text, _token, _agent_type,
                                              repo_key=_repo_key, agent_result=True,
                                              task_id=state.task_id,
                                              seq=state.task.get("event_seq"))

                except Exception as _pe:
                    log.warning(f"complete_task: handler.post_issue_comment failed: {_pe}")
                    if _token:
                        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_issue
                        _post_result_to_issue(_repo, _issue_num, _post_text, _token, _agent_type,
                                              repo_key=_repo_key, agent_result=True,
                                              task_id=state.task_id,
                                              seq=state.task.get("event_seq"))

            if _agent_type == "sre" and _issue_num and _token and not state.asb_reason:
                try:
                    from src.api.session_store import get_parent_issue, get_subtask_issues
                    _parent = get_parent_issue(_repo_key, _issue_id)
                    if _parent:
                        _parent_num = _issue_num_from(_parent)
                        _sub_num = _issue_num
                        if _parent_num and _sub_num and _repo:
                            _post_subtask_completion_to_parent(
                                _repo, _sub_num, _parent_num, _result_text, _token,
                                repo_key=_repo_key)
                            _subs = get_subtask_issues(_repo_key, _parent)
                            _all_done = all(s.get("stage") == "done" or s.get("issue_id") == _issue_id for s in _subs)
                            if _all_done and len(_subs) > 0:
                                _post_all_subtasks_done(
                                    _repo, _parent_num, _subs, _token,
                                    repo_key=_repo_key)
                except Exception as _se:
                    log.warning(f"complete_task subtask post failed: {_se}")
            if _issue_num and _result_text:
                try:
                    from src.kernel.session_manager import db as _db, db_lock as _dl, add_message as _am
                    from src.domains.runtime.engine.result_display import normalize_chat_result
                    with _dl:
                        _c = _rt_db.cursor()
                        _c.execute("SELECT conversation_id FROM issue WHERE repo_key=? AND issue_number=? AND conversation_id!='' LIMIT 1",
                                   (_repo_key, _issue_num))
                        _row = _c.fetchone()
                    if _row and _row[0]:
                        _display, _structured = normalize_chat_result(_result_text)
                        _am(_row[0], "agent", f"[{_agent_type.upper()} Agent] {_display[:3000]}",
                            structured_result=_structured)
                except Exception as _se:
                    log.warning(f"complete_task sync to conversation failed: {_se}")
            if _issue_num and _repo and _token and not state.asb_reason:
                try:
                    _sync_issue_comments_to_conversation(_repo_key, _issue_num, _token, _agent_type, _repo)
                except Exception as _se:
                    log.warning(f"complete_task sync issue comments failed: {_se}")
            if _agent_type == "vod" and _result_text and _issue_id and not state.asb_reason:
                try:
                    _handle_vod_recommend_complete(_repo_key, _issue_id, _result_text, state.task_id, state.task, _token)
                except Exception as _se:
                    log.warning(f"complete_task vod recommend handler failed: {_se}")
            if _agent_type == "sre" and _result_text and not state.asb_reason:
                try:
                    from src.domains.runtime.pipeline.event_pipeline import register_sre_deploy_url
                    register_sre_deploy_url(_repo_key, _result_text)
                except Exception as _se:
                    log.warning(f"complete_task sre deploy_url register failed: {_se}")
                try:
                    from src.domains.runtime.pipeline.event_pipeline import register_scene_deploy_url
                    register_scene_deploy_url(_repo_key, _issue_id, _result_text)
                except Exception as _se:
                    log.warning(f"complete_task scene deploy_url register failed: {_se}")
        except Exception as _pe:
            log.warning(f"complete_task post-completion hooks failed: {_pe}")


def _complete_task_observability(state):
    try:
        from src.domains.insight.public import record_task_terminal
        _terminal = ("completed"
                     if state.exit_code == 0 and not state.post_error
                     else "failed")
        _run_s = -1
        _total_s = -1
        if state.task:
            _now = datetime.now(timezone.utc)
            if state.task.get("started_at"):
                try:
                    _run_s = (_now - datetime.fromisoformat(state.task["started_at"])).total_seconds()
                except Exception:
                    pass
            if state.task.get("created_at"):
                try:
                    _total_s = (_now - datetime.fromisoformat(state.task["created_at"])).total_seconds()
                except Exception:
                    pass
            record_task_terminal(state.task_id, state.task.get("event_type") or state.task.get("agent_type") or "other",
                                 state.task.get("runtime_id", 0), _terminal, _run_s, _total_s)
    except Exception:
        pass
    try:
        from src.domains.insight import public as _obs_public
        _obs_public.emit_event(
            "task:completed"
            if state.exit_code == 0 and not state.post_error else "task:failed",
            task_id=state.task_id, payload={"exit_code": state.exit_code})
    except Exception:
        pass


COMPLETE_TASK_STAGE_FUNCS = (
    _complete_task_leak_and_span,
    _complete_task_load_and_guard,
    _complete_task_evidence_and_verdict,
    _complete_task_delivery_verify,
    _complete_task_redispatch_and_provider,
    _complete_task_result_validity_and_health,
    _complete_task_transient_retry,
    _complete_task_event_finalize,
    _complete_task_fold_fallback,
    _complete_task_build_errors,
    _complete_task_write_terminal,
    _complete_task_log_and_backfill,
    _complete_task_post_hooks,
    _complete_task_observability,
)

COMPLETE_TASK_STAGE_HELPERS = (
    _complete_task_event_archive,
    _complete_task_event_complete,
)


_COMPLETE_TASK_ANNOTATIONS = dict(
    task_id=str,
    result_text=str,
    exit_code=int,
    usage=dict | None,
    revive_from_timeout_failed=bool,
    task_errors=list | None,
    task=dict | None,
    pm=str | None,
    premature=bool | None,
    sig_cause=str | None,
    sig_sandbox_id=str | None,
    output_structured=dict | None,
    dv_result=dict | None,
    pre_output=dict | None,
    revive_to_success=bool | None,
    asb_reason=str | None,
    handoff_status=str | None,
    completion_verdict=dict | None,
    completion_override=bool | None,
    dv_failed=bool | None,
    dv_pending=bool | None,
    wd_failed=bool | None,
    wd_result=dict | None,
    rv_result=dict | None,
    rv_outcome=str | None,
    rv_failed=bool | None,
    term_rd=object,
    status=str | None,
    fold_consumed=bool | None,
    output=dict | None,
    duration=float | None,
    result_show=str | None,
    err_kw=dict | None,
    post_error=dict | None,
    suppress_auto_advance=bool,
    blocking_verdict=dict | None,
)

class CompleteTaskState:
    __slots__ = (
        'task_id',
        'result_text',
        'exit_code',
        'usage',
        'revive_from_timeout_failed',
        'task_errors',
        'task',
        'pm',
        'premature',
        'sig_cause',
        'sig_sandbox_id',
        'output_structured',
        'dv_result',
        'dv_entry',
        'pre_output',
        'revive_to_success',
        'asb_reason',
        'handoff_status',
        'completion_verdict',
        'completion_override',
        'dv_failed',
        'dv_pending',
        'wd_failed',
        'wd_result',
        'rv_result',
        'rv_outcome',
        'rv_failed',
        'term_rd',
        'status',
        'fold_consumed',
        'output',
        'duration',
        'result_show',
        'err_kw',
        'post_error',
        'suppress_auto_advance',
        'blocking_verdict',
    )
    __annotations__ = build_annotations(__slots__, _COMPLETE_TASK_ANNOTATIONS)
    __required__ = frozenset({'task_id', 'result_text', 'exit_code', 'usage', 'revive_from_timeout_failed', 'task_errors'})
    def __init__(self, **fields):
        init_slotted(self, fields, type(self).__required__)

def complete_task(task_id, result_text, exit_code=0, usage=None,
                  revive_from_timeout_failed: bool = False, task_errors=None,
                  suppress_auto_advance: bool = False):
    state = CompleteTaskState(
        task_id=task_id, result_text=result_text, exit_code=exit_code,
        usage=usage, revive_from_timeout_failed=revive_from_timeout_failed,
        task_errors=task_errors, suppress_auto_advance=suppress_auto_advance)
    for _stage in COMPLETE_TASK_STAGE_FUNCS:
        _stage_result = _stage(state)
        if _stage_result is _STAGE_STOP:
            return None


def _rollback_on_db_busy(exc) -> None:
    from src.api.exception_handlers import is_db_busy_error
    if not is_db_busy_error(exc):
        return
    try:
        _rt_db.rollback()
    except Exception:
        pass


def set_task_signal(task_id: str, signal: str, result_text: str = "") -> bool:
    if signal not in ("stream_ended", "self_reported"):
        return False
    try:
        with db_lock:
            c = _rt_db.cursor()
            with bounded_lock_wait(c):
                if signal == "self_reported":
                    c.execute("UPDATE agent_tasks SET self_reported=1, result_text=? "
                              "WHERE id=? AND self_reported=0", (result_text or "", task_id))
                else:
                    c.execute("UPDATE agent_tasks SET stream_ended=1 WHERE id=? AND stream_ended=0", (task_id,))
                _first = c.rowcount > 0
            _rt_db.commit()
        return _first
    except Exception as e:
        from src.kernel.db_lock_metrics import LockAcquireTimeout
        if isinstance(e, LockAcquireTimeout):
            raise
        from src.api.exception_handlers import is_db_busy_error
        if is_db_busy_error(e):
            _rollback_on_db_busy(e)
            raise
        log.warning(f"set_task_signal({signal}) failed for {task_id}: {e}")
        return False


_finalize_locks_guard = threading.Lock()
_finalize_locks: dict[str, list] = {}


_FINALIZE_LOCK_TIMEOUT_SEC = 30.0


def _acquire_finalize_lock(task_id: str, timeout: float | None = None):
    if timeout is None:
        timeout = _FINALIZE_LOCK_TIMEOUT_SEC
    with _finalize_locks_guard:
        slot = _finalize_locks.get(task_id)
        if slot is None:
            slot = _finalize_locks[task_id] = [threading.RLock(), 0]
        slot[1] += 1
        lock = slot[0]
    if not lock.acquire(timeout=timeout):
        _drop_finalize_ref(task_id)
        return None
    return lock


def _drop_finalize_ref(task_id: str) -> None:
    with _finalize_locks_guard:
        slot = _finalize_locks.get(task_id)
        if slot is None:
            return
        slot[1] -= 1
        if slot[1] <= 0:
            _finalize_locks.pop(task_id, None)


def _release_finalize_lock(task_id: str, lock) -> None:
    try:
        lock.release()
    finally:
        _drop_finalize_ref(task_id)


_FINALIZE_DB_LOCK_PREFIX = "grape:finalize:"
_FINALIZE_DB_LOCK_NAME_HASH_LEN = 40


class _FinalizeClaim:

    def __init__(self, task_id: str):
        self.task_id = str(task_id or "")
        leg = hashlib.sha256(self.task_id.encode("utf-8")).hexdigest()
        self.name = _FINALIZE_DB_LOCK_PREFIX + leg[:_FINALIZE_DB_LOCK_NAME_HASH_LEN]
        self._conn = None
        self._held = False

    def acquire(self) -> bool:
        conn = None
        try:
            from src.kernel import db_registry
            conn = db_registry.new_connection("runtime", autocommit=True, pooled=False)
            cur = conn.cursor()
            cur.execute("SELECT GET_LOCK(?, 0)", (self.name,))
            row = cur.fetchone()
            value = None if row is None else row[0]
            if value is None:
                log.warning(f"finalize claim errored task={self.task_id}: lock query NULL")
                self._close(conn)
                return True
            if int(value) == 1:
                self._conn, self._held = conn, True
                return True
            self._close(conn)
            return False
        except RuntimeError as e:
            log.debug(f"finalize claim unsupported task={self.task_id}: {e}")
            self._close(conn)
            return True
        except Exception as e:
            log.warning(f"finalize claim failed task={self.task_id}: {e}")
            self._close(conn)
            return True

    def release(self) -> None:
        if self._conn is None:
            return
        try:
            if self._held:
                cur = self._conn.cursor()
                cur.execute("SELECT RELEASE_LOCK(?)", (self.name,))
                row = cur.fetchone()
                if not (row and int(row[0] or 0) == 1):
                    log.warning(f"finalize claim release missed task={self.task_id}: "
                                f"holding session gone, lock dropped with it")
        except Exception as e:
            log.warning(f"finalize claim release failed task={self.task_id}: {e}")
        finally:
            self._close(self._conn)
            self._conn, self._held = None, False

    @staticmethod
    def _close(conn) -> None:
        if conn is None:
            return
        try:
            conn.close()
        except Exception as e:
            log.debug(f"finalize claim conn close failed: {e}")


def _stream_output_context(task: dict, fallback_text: str) -> tuple[str, dict | None]:
    """优先返回可解析的结构化收尾产出；否则返回用于中间态判定的流文本。"""
    from src.domains.runtime.event_store import parse_agent_output_json
    candidates = []
    if task.get("self_reported") == 1 and task.get("result_text"):
        candidates.append(str(task.get("result_text") or ""))
    if fallback_text:
        candidates.append(str(fallback_text))
    for text in candidates:
        try:
            parsed = parse_agent_output_json(text)
        except Exception as e:  # noqa: BLE001 - 解析异常按无结构化证据
            log.debug(f"stream output parse failed: {e}")
            parsed = None
        if parsed:
            return text, parsed
    if fallback_text:
        return str(fallback_text), None
    return (candidates[0] if candidates else ""), None


_TASKS_COMPLETE_TERMINAL_CONVERGE_ENV = "GRAPE_TASKS_COMPLETE_TERMINAL_CONVERGE"


def tasks_complete_terminal_converge_enabled() -> bool:
    from src.kernel.env_values import env_flag_on
    return env_flag_on(os.environ.get(_TASKS_COMPLETE_TERMINAL_CONVERGE_ENV))


def confirm_task_self_complete_terminal(task_id: str, result_text: str = "",
                                        exit_code: int = 0, status: str = "completed",
                                        usage: dict | None = None,
                                        task_errors=None,
                                        suppress_auto_advance: bool = False) -> dict:
    _status = str(status or "completed").strip().lower()
    if _status not in TASK_TERMINAL_STATUSES:
        return {"converged": False, "reason": "non_terminal_status",
                "status": _status}
    task = get_task(task_id)
    if not task:
        return {"converged": False, "reason": "task_not_found"}
    if task.get("status") in TASK_TERMINAL_STATUSES:
        return {"converged": False, "reason": "already_terminal",
                "already": True, "status": task.get("status")}
    _guard, _skip_reason = _acquire_task_finalize_guard(
        task_id, "confirm_task_self_complete_terminal", "convergence")
    if _guard is None:
        return {"converged": False, "reason": _skip_reason}
    _lock, _claim = _guard
    try:
        task = get_task(task_id) or task
        if task.get("status") in TASK_TERMINAL_STATUSES:
            return {"converged": False, "reason": "already_terminal",
                    "already": True, "status": task.get("status")}
        if _status == "completed":
            complete_task(task_id, result_text or "", exit_code,
                          usage=usage or {}, task_errors=task_errors,
                          suppress_auto_advance=suppress_auto_advance)
        else:
            update_task_status(task_id, _status, exit_code=exit_code,
                               result_text=result_text or "")
        after = get_task(task_id) or {}
        _after_status = after.get("status") or ""
        return {"converged": _after_status in TASK_TERMINAL_STATUSES,
                "status": _after_status, "already": False}
    finally:
        _claim.release()
        _release_finalize_lock(task_id, _lock)


def _acquire_task_finalize_guard(task_id: str, caller: str,
                                 skip_action: str):
    _lock = _acquire_finalize_lock(task_id)
    if _lock is None:
        log.warning(f"{caller}: task {task_id} finalize lock timeout, "
                    f"skip {skip_action}")
        return None, "finalize_lock_timeout"
    _claim = _FinalizeClaim(task_id)
    if not _claim.acquire():
        _release_finalize_lock(task_id, _lock)
        log.info(f"{caller}: task {task_id} already claimed by another finalize, "
                 f"skip {skip_action}")
        return None, "already_claimed"
    return (_lock, _claim), ""


def finalize_by_stream_end(task_id: str, fallback_text: str = "", exit_code: int = 0,
                           usage: dict | None = None, task_errors=None) -> bool:
    task = get_task(task_id)
    if not task:
        return False
    _guard, _skip_reason = _acquire_task_finalize_guard(
        task_id, "finalize_by_stream_end", "duplicate stream-end")
    if _guard is None:
        return False
    _lock, _claim = _guard
    try:
        return _finalize_stream_end_locked(task_id, fallback_text, exit_code, usage, task,
                                           task_errors)
    finally:
        _claim.release()
        _release_finalize_lock(task_id, _lock)


def _finalize_stream_end_locked(task_id: str, fallback_text: str = "", exit_code: int = 0,
                                usage: dict | None = None, task: dict | None = None,
                                task_errors=None) -> bool:
    if task is None or task.get("status") not in TASK_TERMINAL_STATUSES:
        task = get_task(task_id) or task
    if not task:
        return False
    _st = task.get("status")
    if _st == TASK_TIMEOUT_FAILED:
        return revive_timeout_task(task_id, fallback_text or "", exit_code, usage=usage or {})
    if _st in TASK_TERMINAL_STATUSES:
        return False
    try:
        from src.domains.runtime.handoff_guard import resume_pending
        if resume_pending(task):
            log.info(f"finalize_by_stream_end: task {task_id} awaits handoff resume, "
                     f"skip stale stream-end (status={_st})")
            return False
    except Exception as _rp:
        log.debug(f"finalize resume_pending guard skipped task={task_id}: {_rp}")
    _failed_run = False
    if isinstance(exit_code, int) and exit_code != 0:
        _structured_ok = False
        try:
            from src.domains.runtime.event_store import parse_agent_output_json as _poj

            for _cand in (((task.get("result_text") or "")
                           if task.get("self_reported") == 1 else ""),
                          (fallback_text or "")):
                _o = _poj(_cand)
                if _o and _o.get("actions") and _o.get("conclusion"):
                    _structured_ok = True
                    break
        except Exception:
            _structured_ok = False
        if not _structured_ok:
            _failed_run = True
            log.info(f"finalize_by_stream_end: task {task_id} ended exit_code={exit_code} "
                     f"without structured output, skip handoff gate (failed run)")
    try:
        from src.domains.runtime import handoff_guard as _hg
        if _failed_run:
            _rep = {"status": _hg.STATUS_NOT_REQUIRED, "reason": "run_failed"}
        else:
            _rep = _hg.check_task_handoff(task)
        if _rep.get("status") == _hg.STATUS_MISSING:
            # 先识别「等待后台命令」等中间态流结束——不按已完成缺交接
            # 启动新一轮，而是续接原任务（保留 prompt/会话/工作区）；仅真正完成且缺
            # 交接时才进入下方交接校验回队。
            _stream_text, _stream_structured = _stream_output_context(
                task, fallback_text or "")
            if _hg.is_intermediate_stream_end(
                    _stream_text, structured_output=_stream_structured,
                    exit_code=exit_code, task_errors=task_errors):
                _ires = _hg.resume_intermediate_stream_end(
                    task, dict(_rep), source="stream_end") or {}
                try:
                    from src.kernel.handoff_metrics import observe_resume as _obs_ir

                    _obs_ir("started" if _ires.get("started")
                            else (_ires.get("reason") or "skipped"))
                except Exception as _obs_e:  # noqa: BLE001 - 指标失败不影响收尾
                    log.debug(f"finalize intermediate observe_resume skipped "
                              f"task={task_id}: {_obs_e}")
                if _ires.get("started"):
                    log.info(f"finalize_by_stream_end: task {task_id} intermediate stream "
                             f"end requeued to continue original task "
                             f"(node={_rep.get('node')})")
                    return False
                if _ires.get("reason") == "handoff_ok":
                    _rep = _hg.check_task_handoff(task)
        if _rep.get("status") == _hg.STATUS_MISSING:
            # 缺交接不代交办：续跑一次，把交棒出口（a2a / pending_review /
            # awaiting_input）回灌给 agent 补；不可续跑才升级告警。
            _miss = _hg.register_missing_handoff(task, alert_at=1) or {}
            _sent = False
            if (_miss.get("attempt") or 0) == 1:
                _resume = _hg.resume_missing_handoff(
                    task, dict(_rep, attempt=1), source="stream_end") or {}
                try:
                    from src.kernel.handoff_metrics import observe_resume

                    observe_resume("started" if _resume.get("started")
                                   else (_resume.get("reason") or "skipped"))
                except Exception as _obs_e:  # noqa: BLE001 - 指标失败不影响收尾
                    log.debug(f"finalize resume observe_resume skipped "
                              f"task={task_id}: {_obs_e}")
                if _resume.get("started"):
                    log.info(f"finalize_by_stream_end: task {task_id} requeued for "
                             f"handoff resume (node={_rep.get('node')})")
                    return False
                _miss["should_alert"] = True
            if _miss.get("should_alert"):
                _sent = bool(_hg.notify_missing_handoff(
                    task, dict(_rep, attempt=_miss.get("attempt") or 0)))
                if _sent:
                    _hg.mark_alerted(task, _miss.get("attempt") or 0)
            try:
                from src.kernel.handoff_metrics import observe_alert, observe_check

                observe_check(_hg.STATUS_MISSING)
                observe_alert("sent" if _sent else "deferred")
            except Exception:
                pass
            log.info(f"finalize_by_stream_end: task {task_id} completes with missing handoff "
                     f"(attempt={_miss.get('attempt')}, "
                     f"should_alert={_miss.get('should_alert')}, "
                     f"notified={_sent}, node={_rep.get('node')})")
        elif _rep.get("status") == _hg.STATUS_OK and _rep.get("reused_seq"):
            log.info(f"finalize_by_stream_end: task {task_id} handoff reused "
                     f"reused_seq={_rep.get('reused_seq')} "
                     f"reason={_rep.get('reason')}")
    except Exception as e:
        log.warning(f"finalize_by_stream_end: handoff gate skipped task={task_id}: {e}")
    result_text = fallback_text or ""
    if task.get("self_reported") == 1 and task.get("result_text"):
        _stored = task.get("result_text") or ""
        try:
            import json as _j
            _d = _j.loads(_stored)
            if isinstance(_d, dict) and (_d.get("actions") or _d.get("conclusion")):
                result_text = _stored
        except Exception:
            pass
    complete_task(task_id, result_text, exit_code, usage=usage or {},
                  task_errors=task_errors)
    return True


def _is_pending_self_report_timeout(task: dict) -> bool:
    _errs = str(task.get("errors") or "")
    if not _errs:
        return False
    if TIMEOUT_SOURCE_MARKER in _errs:
        return True
    return ("内未自报完成/失败" in _errs) or ("pending_self_report 超时" in _errs)


def revive_timeout_task(task_id, result_text: str = "", exit_code: int = 0,
                        usage: dict | None = None) -> bool:
    task = get_task(task_id)
    if not task or task.get("status") != TASK_TIMEOUT_FAILED:
        return False
    if task.get("revived_at"):
        log.info(f"revive skipped: task {task_id} already revived at {task['revived_at']}")
        return False
    from src.domains.runtime.event_store import parse_agent_output_json
    _out = parse_agent_output_json(result_text or "")
    if not (_out and _out.get("actions") and _out.get("conclusion")):
        log.info(f"revive skipped: task {task_id} late result has no complete structured output")
        return False
    if not _is_pending_self_report_timeout(task):
        log.info(f"revive skipped: task {task_id} was not failed by the timeout sweep "
                 f"(business failure stays failed)")
        return False
    _dead_at = _epoch_of(task.get("completed_at"))
    if _dead_at is not None:
        _age = datetime.now(timezone.utc).timestamp() - _dead_at
        if _age > TIMEOUT_REVIVE_WINDOW_SECONDS:
            log.info(f"revive skipped: task {task_id} judged {_age:.0f}s ago "
                     f"(window={TIMEOUT_REVIVE_WINDOW_SECONDS}s)")
            return False
    with db_lock:
        c = _rt_db.cursor()
        c.execute(
            "UPDATE agent_tasks SET status='running', completed_at=NULL, exit_code=NULL, "
            "revived_at=? WHERE id=? AND status='timeout_failed' "
            "AND (revived_at IS NULL OR revived_at='')",
            (datetime.now(timezone.utc).isoformat(), task_id)
        )
        _ok = c.rowcount > 0
        _rt_db.commit()
    if not _ok:
        log.info(f"revive skipped: task {task_id} changed state concurrently")
        return False
    log.info(f"timeout revive: task {task_id} timeout_failed -> running "
             f"(late structured result, re-finalizing)")
    complete_task(task_id, result_text or "", 0 if exit_code is None else exit_code,
                  usage=usage or {}, revive_from_timeout_failed=True)
    return True


def mark_task_blocked_by_verdict(task_id: str, task: dict, result_text: str,
                                 info: dict) -> dict:
    from src.domains.runtime.task_verdict import (
        blocking_error_entry, blocking_failure_info, declare_issue_blocked)
    try:
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile
        _span = feature_span("task_verdict.blocked",
                             {"task_id": str(task_id),
                              "verdict": str((info or {}).get("verdict") or "")})
        _prof = feature_profile({"feature": "task_verdict",
                                 "operation": "blocked"})
    except Exception:
        from contextlib import nullcontext
        _span = nullcontext()
        _prof = nullcontext()
    with _span:
        with _prof:
            return _mark_task_blocked_by_verdict_inner(
                task_id, task, result_text, info)


def _mark_task_blocked_by_verdict_inner(task_id: str, task: dict,
                                        result_text: str, info: dict) -> dict:
    from src.domains.runtime.task_verdict import (
        blocking_error_entry, blocking_failure_info, declare_issue_blocked)
    _now = datetime.now(timezone.utc).isoformat()
    _entry = blocking_error_entry(info)
    update_task_status(
        task_id, TASK_BLOCKED, exit_code=1, result_text=result_text or "",
        errors=json.dumps([_entry], ensure_ascii=False), completed_at=_now)
    _seq = int((task or {}).get("event_seq") or 0)
    if _seq:
        structured = None
        try:
            import json as _j
            _parsed = _j.loads(result_text or "")
            if isinstance(_parsed, dict):
                structured = _parsed
        except (TypeError, ValueError):
            structured = None
        if not isinstance(structured, dict):
            structured = dict(info)
        _reason = str(info.get("blocked_reason") or "")
        try:
            from src.domains.runtime.event_store import update_event_complete
            update_event_complete(
                _seq, "failed", exit_code=1, completed_at=_now,
                result=opt_truncate(_reason or "blocked", "GRAPE_TASK_FAILURE_RESULT_MAX"),
                structured_output=structured,
                failure_info=blocking_failure_info(info),
                task_id=task_id,
                repo_key=str((task or {}).get("repo_key") or ""),
                issue_id=str((task or {}).get("issue_id") or ""))
        except Exception as e:
            log.warning(f"task verdict: update blocked event failed task={task_id} "
                        f"seq={_seq}: {e}")
    _decl = {}
    try:
        _decl = declare_issue_blocked(task or {}, info) or {}
    except Exception as e:
        log.warning(f"task verdict: declare issue blocked failed task={task_id}: {e}")
    log.info(f"task verdict blocked task={task_id} "
             f"verdict={str((info or {}).get('verdict') or '')} "
             f"declared={bool(_decl.get('declared'))}")
    return {
        "declared": bool(_decl.get("declared")),
        "reason": str(_decl.get("reason") or ""),
        "issue_status": str(_decl.get("status") or ""),
        "blocked_reason": str(info.get("blocked_reason") or ""),
        "resume_entry": str(info.get("resume_entry") or ""),
    }


def enrich_task_on_late_report(task_id: str, result_text: str = "") -> str:
    task = get_task(task_id)
    if not task:
        return "noop"
    status = task.get("status") or ""
    if status not in ("completed", "failed") or task.get("self_reported") != 1:
        return "noop"
    _raw = result_text or (task.get("result_text") or "")
    structured = None
    _parsed = None
    try:
        import json as _j
        _d = _j.loads(_raw)
        if isinstance(_d, dict) and (_d.get("actions") or _d.get("conclusion")):
            structured = _raw
            _parsed = _d
    except Exception:
        structured = None
    if structured is None:
        return "noop"
    from src.domains.runtime.task_verdict import blocking_verdict_of
    _blocking = blocking_verdict_of(_parsed)
    if _blocking:
        mark_task_blocked_by_verdict(task_id, task, structured, _blocking)
        return "blocked"

    _event_seq = task.get("event_seq")
    if status == "completed":
        if _event_seq:
            try:
                with db_lock:
                    _r = _rt_db.cursor().execute(
                        "SELECT structured_output FROM events WHERE seq=?", (_event_seq,)).fetchone()
                if _r and (_r[0] or "").strip() not in ("", "null"):
                    return "already"
            except Exception as _swallow_e:
                log.warning(f"enrich_task_on_late_report: swallowed exception: {_swallow_e}")
                _record_swallowed("service.enrich_task_on_late_report")
            _set_task_late_result(task_id, task, structured, status="completed")
            return "attached"
        return "already"
    if task.get("exit_code") not in (0, None):
        return "already"
    from src.domains.runtime.engine.delivery_verify import (
        delivery_unverified_error_entry, is_a2a_entered, is_delivery_unverified,
        record_delivery_state, resolve_delivery_mode_for_task,
        verify_coding_delivery_safe)
    _dm = resolve_delivery_mode_for_task(task)
    _dv = verify_coding_delivery_safe(
        task.get("repo_key") or "", task.get("issue_id") or "",
        task.get("agent_type") or "", task.get("skill") or "",
        is_a2a_entered(task.get("event_type")),
        delivery_mode=_dm.get("delivery_mode"),
        workdir=task.get("cwd") or "", since=task.get("started_at") or "")
    record_delivery_state(
        task.get("repo_key") or "", task.get("event_seq"), _dv,
        _dm.get("delivery_mode_source") or "")
    if is_delivery_unverified(_dv):
        try:
            from src.domains.runtime.engine.transient_retry import _append_task_error
            _append_task_error(
                task_id, delivery_unverified_error_entry(_dv, task.get("skill") or ""))
        except Exception as e:
            log.warning(f"enrich late report: record delivery unverified failed for "
                        f"{task_id}: {e}")
        log.warning(f"enrich late report: task {task_id} promotion blocked by delivery "
                    f"verify (code={_dv.get('code')}), keep failed")
        return "blocked"
    if _dv and _dv.get("pending_recheck"):
        try:
            from src.domains.runtime.engine.delivery_verify import pending_recheck_entry
            from src.domains.runtime.engine.transient_retry import _append_task_error
            _append_task_error(
                task_id, pending_recheck_entry(_dv, task.get("skill") or ""))
        except Exception as e:
            log.warning(f"enrich late report: record pending recheck failed for "
                        f"{task_id}: {e}")
    _set_task_late_result(task_id, task, structured, status="completed")
    return "promoted"


def _set_task_late_result(task_id: str, task: dict, result_text: str, status: str):
    _now_iso = datetime.now(timezone.utc).isoformat()
    _event_seq = task.get("event_seq") or 0
    _task_repo = task.get("repo_key") or ""
    _task_issue = task.get("issue_id") or ""
    from src.kernel.lock_instrument import event_lock
    from src.domains.runtime.event_store import _event_owner_mismatch
    with db_lock, event_lock(_event_seq):
        c = _rt_db.cursor()
        if _event_seq and _task_repo and _task_issue:
            c.execute("SELECT repo_key, issue_id FROM events WHERE seq=?", (_event_seq,))
            _ev_row = c.fetchone()
            if _ev_row and _event_owner_mismatch(
                    _ev_row[0], _ev_row[1], _task_repo, _task_issue):
                log.warning(
                    f"task {task_id} late self-report ownership mismatch — "
                    f"event seq={_event_seq} actual repo={_ev_row[0] or ''} "
                    f"issue={_ev_row[1] or ''}, expected repo={_task_repo} "
                    f"issue={_task_issue}; reject {status} write (Issue #6409)")
                return
        try:
            with bounded_lock_wait(c):
                c.execute(
                    "UPDATE agent_tasks SET status=?, result_text=?, exit_code=CASE WHEN ?='completed' THEN 0 ELSE exit_code END, "
                    "completed_at=? WHERE id=? AND status IN ('completed','failed')",
                    (status, result_text, status, _now_iso, task_id))
                if _event_seq:
                    c.execute(
                        "UPDATE events SET status=?, structured_output=?, result=?, completed_at=? WHERE seq=?",
                        (status, result_text, result_text, _now_iso, _event_seq))
        except Exception as _e:
            _rollback_on_db_busy(_e)
            raise
        _rt_db.commit()
    try:
        from src.kernel.auth_sdk.leak_guard import scan_task_output
        _lk = scan_task_output(result_text, session_key=str(task_id),
                               source="late self-report")
        if _lk.get("hits"):
            try:
                from src.domains.runtime.engine.auth_metrics import record_token_leak
                record_token_leak("revoked" if _lk.get("revoked") else "unverified")
            except Exception:
                pass
    except Exception as _lke:
        log.warning(f"late self-report: leak scan failed task={task_id}: {_lke}")
    log.info(f"task {task_id} late self-report: {status} + structured attached (enrich)")


def overwrite_task_result(task_id: str, result_text: str, expected_result_text: str = "") -> str:
    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
        _row = c.fetchone()
        _event_seq = _row[0] if _row else None
        try:
            with bounded_lock_wait(c):
                c.execute(
                    "UPDATE agent_tasks SET result_text=? WHERE id=? "
                    "AND status IN ('completed','failed') AND result_text=?",
                    (result_text or "", task_id, expected_result_text or ""))
                _ok = c.rowcount > 0
                if _ok and _event_seq:
                    c.execute(
                        "UPDATE events SET structured_output=?, result=? WHERE seq=?",
                        (result_text or "", result_text or "", _event_seq))
        except Exception as _e:
            _rollback_on_db_busy(_e)
            raise
        _rt_db.commit()
    if _ok:
        try:
            from src.kernel.auth_sdk.leak_guard import scan_task_output
            scan_task_output(result_text, session_key=str(task_id),
                             source="result overwrite")
        except Exception as _lko:
            log.warning(f"overwrite_task_result: leak scan failed task={task_id}: {_lko}")
        log.info(f"task {task_id} self-report result overwritten via CAS (storage-only, no side effects)")
    else:
        log.info(f"task {task_id} self-report overwrite conflict (status or expected_result_text mismatch)")
    return "overwritten" if _ok else "conflict"


def _handle_vod_recommend_complete(repo_key: str, issue_id: str, result_text: str,
                                   task_id: str, task: dict, repo_gitcode_token: str = ""):
    import re as _re
    _task_prompt = ""
    try:
        from src.kernel.session_manager import db as _rdb, db_lock as _rdb_lock
        with _rdb_lock:
            c = _rt_db.cursor()
            c.execute("SELECT prompt FROM agent_tasks WHERE id=?", (task_id,))
            _trow = c.fetchone()
            _task_prompt = _trow[0] if _trow else ""
    except Exception:
        pass
    if not (_task_prompt and "智能推荐器" in _task_prompt and "{{SKILL_DIR}}" not in _task_prompt):
        return

    _rec_scene = ""
    try:
        from src.domains.runtime.event_store import parse_agent_output_json
        _scene_out = parse_agent_output_json(result_text) or {}
        _rec_scene = _scene_out.get("scene_id", "") or ""
    except Exception:
        pass
    if not _rec_scene:
        _m_rec = _re.search(r'"scene_id"\s*:\s*"([^"]*)"', result_text)
        _rec_scene = _m_rec.group(1) if _m_rec else ""

    if not _rec_scene:
        log.info(f"VOD recommend: no scene_id for {issue_id}, pipeline terminated")
        return

    from src.api.session_store import set_issue_scene
    from src.domains.runtime.engine.engine_select import _repo_user_id
    from src.domains.runtime.scene_owner_uid import resolve_scene_owner_uid
    _vod_issue_creator = ""
    try:
        from src.kernel.session_manager import db as _evdb, db_lock as _evdb_lock
        with _evdb_lock:
            _ec = _rt_db.cursor()
            _ec.execute(
                "SELECT actor FROM events WHERE repo_key=? AND issue_id=? AND actor!='' "
                "ORDER BY seq ASC LIMIT 1",
                (repo_key, issue_id))
            _erow = _ec.fetchone()
            if _erow:
                _vod_issue_creator = _erow[0] or ""
    except Exception:
        pass
    _vod_uid = resolve_scene_owner_uid(
        repo_key, _rec_scene, candidates=(_vod_issue_creator,),
        preferred_uid=_repo_user_id(repo_key, issue_creator=_vod_issue_creator)) or None
    set_issue_scene(repo_key, issue_id, _rec_scene, scene_user_id=_vod_uid)
    log.info(f"VOD recommend: scene_id={_rec_scene} set for {issue_id} uid={_vod_uid or 'preserve'}")

    from src.domains.mgmt.pipeline_config import get_first_node, get_pipeline_config
    _vod_node = get_first_node(_rec_scene, repo_key=repo_key)
    if not _vod_node:
        _pcfg = get_pipeline_config(_rec_scene, repo_key=repo_key)
        _nodes = (_pcfg or {}).get("nodes", [])
        if _nodes:
            _vod_node = _nodes[0]
    if not _vod_node:
        log.warning(f"VOD recommend: no vod node for scene={_rec_scene}, skip redispatch")
        return

    _vod_skill = _vod_node.get("skill", "vod")

    _issue_num = str(issue_id).lstrip("#")
    _evt = {
        "repository": task.get("account") or "",
        "issue_id": issue_id,
        "payload": {"issue_number": _issue_num,
                    "issue": {"number": native_issue_number(_issue_num) if is_native_issue_ident(_issue_num) else _issue_num}},
    }
    _runtime_id = task.get("runtime_id") or 0
    try:
        from src.domains.mgmt.public import get_all_bot_usernames
        _evt["_bot_opened"] = _vod_issue_creator in (get_all_bot_usernames() or [])
    except Exception:
        pass
    from src.domains.runtime.pipeline.event_pipeline import _redispatch_vod_after_recommend
    _role = _redispatch_vod_after_recommend(repo_key, issue_id, _vod_skill, _evt, _runtime_id)
    if _role:
        log.info(f"VOD recommend: redispatch role={_role} for {issue_id}")


def _fetch_issue_comments(repo_key: str, repo: str, issue_num: str, token: str) -> list:
    try:
        from src.domains.runtime.pipeline.event_pipeline import _list_issue_comments_card
        return _list_issue_comments_card(repo_key, repo, issue_num, token)
    except Exception:
        return []


def _task_created_key(value):
    _v = (value or "").strip()
    if not _v:
        return (0, 0.0, "")
    try:
        _dt = datetime.fromisoformat(_v.replace(" ", "T"))
        if _dt.tzinfo is None:
            _dt = _dt.replace(tzinfo=timezone.utc)
        return (1, _dt.timestamp(), _v)
    except Exception:
        return (0, 0.0, _v)


def _task_errors_json(task_id):
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
            row = c.fetchone()
        if row and row[0]:
            try:
                v = json.loads(row[0])
                return v if isinstance(v, list) else [str(v)]
            except Exception:
                return [str(row[0])]
    except Exception:
        pass
    return []


def _task_elapsed_ms(task) -> int | None:
    if not isinstance(task, dict):
        return None
    try:
        from datetime import datetime, timezone

        def _dt(v):
            if not v:
                return None
            _v = datetime.fromisoformat(str(v))
            if _v.tzinfo is None:
                _v = _v.replace(tzinfo=timezone.utc)
            return _v

        _start = _dt(task.get("started_at") or task.get("created_at"))
        if not _start:
            return None
        _end = _dt(task.get("completed_at")) or datetime.now(timezone.utc)
        _ms = max(0, int((_end - _start).total_seconds() * 1000))
        return _ms if _ms <= 24 * 3600 * 1000 else None
    except Exception:
        return None


def _strip_task_diagnostics(errors_raw):
    _raw = str(errors_raw or "")
    if not _raw.lstrip().startswith("["):
        return errors_raw
    try:
        _vals = json.loads(_raw)
    except Exception:
        return errors_raw
    if not isinstance(_vals, list):
        return errors_raw
    _kept = [e for e in _vals if not (isinstance(e, dict) and e.get("diagnostic"))]
    return json.dumps(_kept, ensure_ascii=False) if _kept else ""


def friendly_failure_hint(task: dict | None) -> tuple[str, str]:
    if not task:
        return "任务不存在或已被清理", "请重新发起对话重试"
    _errors = _strip_task_diagnostics(task.get("errors") or "")
    _result = task.get("result_text") or ""
    _stderr = task.get("stderr") or ""
    _exit = task.get("exit_code")
    _haystack = " ".join(str(x) for x in [_errors, _result, _stderr])
    if "NO_TOKEN_AVAILABLE" in _haystack or "no token available" in _haystack:
        return "仓库未配置可用凭据", "请检查仓库的机器人/token 配置后重试"
    for _code, _msg in _R16_ERROR_MESSAGES.items():
        if _code in _haystack:
            return "登录/授权状态失效（%s）" % _msg, "请重新授权后重试"
    try:
        from src.domains.runtime.engine.model_failure import (
            detect_cloudwaf_block)
    except Exception as _wim:
        log.warning(f"friendly_failure_hint: import model_failure failed: {_wim}")
        detect_cloudwaf_block = None
    if detect_cloudwaf_block is not None:
        try:
            _waf = detect_cloudwaf_block(_haystack)
            if _waf.get("blocked") or "LLM_WAF_BLOCKED" in _haystack:
                _eid = _waf.get("event_id") or ""
                _msg = "LLM 代理被 WAF 拦截（CloudWAF 418）"
                if _eid:
                    _msg += f"，WAF 事件 ID {_eid}"
                return _msg, "请稍后重试；若持续出现请联系管理员处理 WAF 策略"
        except Exception as _waf_err:
            log.warning(f"friendly_failure_hint: WAF 识别失败: {_waf_err}")
    try:
        from src.domains.runtime.engine.model_failure import (
            CATEGORY_NETWORK, CATEGORY_QUOTA, CATEGORY_TIMEOUT,
            classify_model_failure, format_user_message, log_failure)
        _mf = classify_model_failure(_haystack, _exit, has_output=bool(_result.strip()))
        if _mf.get("category") in (CATEGORY_QUOTA, CATEGORY_TIMEOUT, CATEGORY_NETWORK):
            _attempts = 0
            try:
                _parsed = json.loads(_errors) if str(_errors or "").lstrip().startswith("[") else []
                if isinstance(_parsed, list):
                    _attempts = sum(
                        1 for e in _parsed
                        if isinstance(e, dict)
                        and e.get("error_code") in ("TRANSIENT_RETRY", "TRANSIENT_RETRY_EXHAUSTED"))
            except Exception:
                _attempts = 0
            _can_resume = not any(
                _m in _haystack.lower() for _m in
                ("session not found", "retrying without session", "session lost"))
            _model = str(task.get("engine_name_snapshot") or task.get("runtime_name") or "")
            _elapsed_ms = _task_elapsed_ms(task)
            log_failure(_mf, session_id=str(task.get("agent_session_id") or task.get("id") or ""),
                        model=_model, elapsed_ms=_elapsed_ms, attempts=_attempts,
                        source="friendly_failure_hint")
            from src.kernel.config import GRAPE_TRANSIENT_RETRY_MAX as _RETRY_MAX
            _hint = format_user_message(
                _mf, attempts=_attempts,
                max_retries=(_RETRY_MAX if _attempts else 0),
                elapsed_ms=_elapsed_ms, model=_model, can_resume=_can_resume)
            _action = {
                CATEGORY_QUOTA: "请在「自定义模型」配置自有 API-Key 后重试，或等待额度刷新",
                CATEGORY_TIMEOUT: "请稍后重试，或简化问题后重发；同一会话可继续追问",
                CATEGORY_NETWORK: "请检查网络后重试；同一会话可继续追问",
            }[_mf["category"]]
            if not _can_resume:
                _hint += "原会话上下文已失效，无法从断点续跑，已尝试开启新会话。"
                _action = "请重新发起对话；若仍失败请参考任务详情或 worker 日志排障"
            return _hint, _action
    except Exception as _mfe:
        log.warning(f"friendly_failure_hint: model failure classify failed: {_mfe}")
    _eng_cli_markers = ("engine exit_code", "SQLiteError", "no such column", "databaseMigrations",
                        "localMigrations", "migration", "cli not found", "exit_code=")
    if any(_m in _haystack.lower() or _m in _haystack for _m in _eng_cli_markers):
        _detail = ""
        if _exit is not None:
            _detail = f"（exit_code={_exit}）"
        return (f"引擎执行异常{_detail}：本地引擎 CLI 可能损坏或与数据版本不兼容",
                "请检查所选 worker 上的引擎是否正常，或更换引擎后重试")
    if (_exit is not None and (str(_exit).startswith("-") or int(_exit or 0) < 0)) \
            or "timed out" in _haystack.lower() or "timeout" in _haystack.lower() \
            or "超时" in _haystack:
        return "任务执行超时", "请稍后重试，或简化问题后重发"
    _raw = ""
    for _src in (_errors, _result, _stderr):
        if _src:
            _raw = str(_src)
            break
    _raw = " ".join(_raw.split())[:200]
    if not _raw:
        _raw = "引擎未报告具体错误信息"
    return f"执行失败：{_raw}", "请参考任务详情或 worker 日志排障"


_BASELINE_REPEAT_THRESHOLD_DEFAULT = 3
_BASELINE_REPEAT_WINDOW_DEFAULT_SECONDS = 3600.0
_GENERIC_FAILURE_LOG_LIMIT_DEFAULT = 500
_BASELINE_ESCALATE_THRESHOLD_DEFAULT = 2
_baseline_failure_state = {}
_baseline_failure_lock = threading.Lock()


def _baseline_repeat_threshold() -> int:
    try:
        return max(1, int(os.environ.get("GRAPE_BASELINE_REPEAT_THRESHOLD", "") or
                          _BASELINE_REPEAT_THRESHOLD_DEFAULT))
    except Exception:
        return _BASELINE_REPEAT_THRESHOLD_DEFAULT


def _baseline_repeat_window_seconds() -> float:
    try:
        return max(1.0, float(os.environ.get("GRAPE_BASELINE_REPEAT_WINDOW_SECONDS", "") or
                              _BASELINE_REPEAT_WINDOW_DEFAULT_SECONDS))
    except Exception:
        return _BASELINE_REPEAT_WINDOW_DEFAULT_SECONDS


def _baseline_escalate_threshold() -> int:
    try:
        return max(1, int(os.environ.get("GRAPE_BASELINE_ESCALATE_THRESHOLD", "") or
                          _BASELINE_ESCALATE_THRESHOLD_DEFAULT))
    except (TypeError, ValueError):
        return _BASELINE_ESCALATE_THRESHOLD_DEFAULT


def _baseline_escalate_enabled() -> bool:
    raw = str(os.environ.get("GRAPE_BASELINE_ESCALATE", "1") or "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _generic_failure_log_limit() -> int:
    try:
        return max(400, int(os.environ.get("GRAPE_FAILURE_LOG_LIMIT", "") or
                            _GENERIC_FAILURE_LOG_LIMIT_DEFAULT))
    except Exception:
        return _GENERIC_FAILURE_LOG_LIMIT_DEFAULT


def _format_failure_error(error):
    from src.domains.runtime.engine.repogit import (
        WorkspaceBaselineError, parse_baseline_error_text,
    )
    if isinstance(error, WorkspaceBaselineError):
        return error.format_one_line(), error.to_dict()
    text = str(error or "")
    fields = parse_baseline_error_text(text)
    if fields:
        return text, fields
    limit = _generic_failure_log_limit()
    if len(text) > limit:
        return f"{text[:limit]}…(truncated {len(text) - limit} chars)", None
    return text, None


def _baseline_issue_key(issue) -> str:
    return str(issue or "-").strip().lstrip("#") or "-"


_BASELINE_ESCALATED_MARKER = "BASELINE_FAILURE_ESCALATED"
_PERSISTED_BASELINE_SCAN_LIMIT = 500


def _parse_task_ts(value) -> float:
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc).timestamp()
        except Exception:
            continue
    return 0.0


def _errors_has_code(errors_raw, code: str, reason: str = "") -> bool:
    if not code:
        return False
    vals = errors_raw
    if isinstance(errors_raw, str):
        try:
            vals = json.loads(errors_raw)
        except Exception:
            if code not in errors_raw:
                return False
            if not reason:
                return True
            from src.domains.runtime.engine.repogit import parse_baseline_error_text
            return str(parse_baseline_error_text(errors_raw).get("reason") or "") == reason
    if not isinstance(vals, list):
        vals = [str(vals or "")]
    for entry in vals:
        if isinstance(entry, dict):
            if str(entry.get("error_code") or "") != code:
                continue
            if not reason or str(entry.get("reason") or "") == reason:
                return True
        elif isinstance(entry, str) and code in entry:
            if not reason:
                return True
            from src.domains.runtime.engine.repogit import parse_baseline_error_text
            if str(parse_baseline_error_text(entry).get("reason") or "") == reason:
                return True
    return False


def _persisted_baseline_failure_stats(repo_key: str, issue, error_type: str,
                                      window: float, reason: str = "") -> dict | None:
    if not repo_key:
        return None
    issue_key = _baseline_issue_key(issue)
    if issue_key == "-" or not error_type:
        return None
    now = time.time()
    window_start = now - window
    try:
        with _rt_read_ctx() as c:
            c.execute(
                "SELECT id, created_at, completed_at, status, errors FROM agent_tasks "
                "WHERE repo_key=? AND issue_id IN (?, ?) "
                "ORDER BY created_at DESC LIMIT ?",
                (repo_key, issue_key, f"#{issue_key}",
                 _PERSISTED_BASELINE_SCAN_LIMIT))
            rows = c.fetchall() or []
    except Exception as e:
        log.warning(f"baseline breaker: persisted failure query failed repo={repo_key} "
                    f"issue=#{issue_key}: {e}")
        return None
    success_at = 0.0
    parsed = []
    for row in rows:
        created_at = _parse_task_ts(row[1])
        completed_at = _parse_task_ts(row[2])
        status = str(row[3] or "")
        errors_raw = row[4]
        parsed.append((str(row[0] or ""), created_at, status, errors_raw))
        if status == "completed":
            done = completed_at or created_at
            if done > success_at:
                success_at = done
    count = 0
    first_at = 0.0
    last_at = 0.0
    escalated = False
    seen = set()
    for tid, created_at, status, errors_raw in parsed:
        if status not in ("failed", "timeout_failed", "blocked", "cancelled"):
            continue
        if created_at < window_start:
            continue
        if success_at and created_at <= success_at:
            continue
        if not _errors_has_code(errors_raw, error_type, reason):
            continue
        if tid in seen:
            continue
        seen.add(tid)
        count += 1
        first_at = created_at if not first_at else min(first_at, created_at)
        last_at = max(last_at, created_at)
        if _errors_has_code(errors_raw, _BASELINE_ESCALATED_MARKER):
            escalated = True
    return {"count": count, "first_at": first_at or now,
            "last_at": last_at or now, "escalated": escalated}


def _append_task_error_marker(task_id: str, code: str,
                              message: str = "baseline failure breaker escalated once") -> str:
    if not task_id:
        return "no_task"
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
            row = c.fetchone()
            errs = []
            if row and row[0]:
                try:
                    errs = json.loads(row[0])
                    if not isinstance(errs, list):
                        errs = [str(errs)]
                except Exception:
                    errs = [str(row[0])]
            if any(isinstance(e, dict) and e.get("error_code") == code for e in errs):
                return "present"
            errs.append({"error_code": code, "message": message})
            errs = errs[:1] + errs[1:][-4:] if len(errs) > 5 else errs
            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                      (json.dumps(errs), task_id))
            _rt_db.commit()
        return "appended"
    except Exception as e:
        log.warning(f"baseline breaker: append escalation marker failed task={task_id}: {e}")
        return "failed"


def _record_baseline_failure(issue, reason, task_id: str = "", repo_key: str = "",
                             error_type: str = "") -> dict:
    key = _baseline_issue_key(issue)
    r = str(reason or "unknown")
    now = time.time()
    window = _baseline_repeat_window_seconds()
    threshold = _baseline_repeat_threshold()
    esc_threshold = _baseline_escalate_threshold()
    tid = str(task_id or "").strip()
    with _baseline_failure_lock:
        st = _baseline_failure_state.get(key)
        if (not st or st.get("reason") != r
                or (now - float(st.get("last_at") or 0)) > window):
            st = {"reason": r, "count": 0, "first_at": now, "escalated": False}
        deduped = bool(tid) and st.get("last_task") == tid \
            and (now - float(st.get("last_at") or 0)) <= window
        if not deduped:
            st["count"] += 1
            st["last_task"] = tid
        st["last_at"] = now
        _baseline_failure_state[key] = st
        memory = {
            "count": st["count"],
            "first_at": st["first_at"],
            "last_at": st["last_at"],
            "escalated": bool(st.get("escalated")),
        }
    persisted = _persisted_baseline_failure_stats(
        repo_key, key, error_type, window, reason=r) if repo_key else None
    if persisted is not None:
        count = max(int(persisted.get("count") or 0), int(memory["count"] or 0), 0)
        first_candidates = [float(v) for v in
                            (persisted.get("first_at"), memory["first_at"]) if v]
        first_at = min(first_candidates) if first_candidates else now
        last_at = max(float(persisted.get("last_at") or 0),
                      float(memory["last_at"] or 0)) or now
        escalated = bool(persisted.get("escalated")) or memory["escalated"]
    else:
        count = memory["count"]
        first_at = memory["first_at"]
        last_at = memory["last_at"]
        escalated = memory["escalated"]
    return {
        "issue": key,
        "reason": r,
        "count": count,
        "first_at": first_at,
        "last_at": last_at,
        "window_seconds": window,
        "threshold": threshold,
        "triggered": count >= threshold,
        "task_id": tid,
        "deduped": deduped,
        "escalate_threshold": esc_threshold,
        "escalated": escalated,
        "escalate": count >= esc_threshold and not escalated,
    }


def _reset_baseline_failure(issue) -> None:
    with _baseline_failure_lock:
        _baseline_failure_state.pop(_baseline_issue_key(issue), None)


def _mark_issue_needs_human_label(repo_key: str, issue_num, label: str = "needs-human") -> str:
    if not repo_key:
        return "no_repo"
    try:
        from src.domains.mgmt.public import create_provider_from_repo_key
        from src.domains.runtime.vcs.api_client import VcsApiClient
        from src.kernel.repo_key import parse_repo_key
        from src.kernel.token_resolver import TokenResolver

        provider = create_provider_from_repo_key(repo_key)
        token = TokenResolver(provider).get_token(repo_key) if provider else ""
        if not token:
            return "no_token"
        _prov, owner, name = parse_repo_key(repo_key)
        client = VcsApiClient(_prov, token, owner, name)
        res = client.add_issue_labels(int(str(issue_num).lstrip("#")), [label])
        if not isinstance(res, dict) or "error" in res:
            log.warning(f"baseline escalation: label write failed issue=#{issue_num} "
                        f"repo={repo_key} res={str(res)[:200]}")
            return "failed"
        return "unchanged" if res.get("changed") is False else "applied"
    except Exception as e:
        log.warning(f"baseline escalation: label write exception issue=#{issue_num}: {e}")
        return "failed"


def _notify_baseline_escalation(repo_key: str, issue_num, reason: str, count: int,
                                threshold: int, detail: str = "") -> str:
    text = (f"⚠️ Issue #{issue_num} 连续 {count} 次同因失败（{reason}），已升级人工处理：\n"
            f"1) 已打 needs-human 标签并暂停自动重派；\n"
            f"2) 工作区基线自愈对齐未成功，请核对分支与基线差异后手工处置。")
    if detail:
        text += f"\n现场：{detail}"
    try:
        from src.domains.runtime.im import notify as im_notify
        res = im_notify.notify_repo_group(repo_key, "pipeline_failed", text,
                                          issue_number=int(str(issue_num).lstrip("#")))
        if (res or {}).get("queued"):
            return "repo_group"
    except Exception as e:
        log.warning(f"baseline escalation: im group notify failed issue=#{issue_num}: {e}")
    try:
        from src.domains.runtime.im import notify as im_notify
        im_notify.notify_issue_event(repo_key, issue_num, "needs_human", text)
        return "issue_owner"
    except Exception as e:
        log.warning(f"baseline escalation: im notify failed issue=#{issue_num}: {e}")
        return "none"


def _escalate_baseline_issue(task: dict, struct: dict, record: dict) -> dict:
    out = {"escalated": False, "label": "", "pause": "", "im": "", "reason": ""}
    if not record.get("escalate"):
        return out
    issue_num = str((struct or {}).get("issue") or record.get("issue") or "").lstrip("#")
    if not issue_num:
        out["reason"] = "no_issue"
        return out
    repo_key = str((task or {}).get("repo_key") or "")
    reason = str(record.get("reason") or "diverged")
    count = int(record.get("count") or 0)
    threshold = int(record.get("escalate_threshold") or _baseline_escalate_threshold())
    with _baseline_failure_lock:
        st = _baseline_failure_state.get(_baseline_issue_key(issue_num))
        if not st or st.get("escalated"):
            return out
        st["escalated"] = True
    out["marker"] = _append_task_error_marker(
        str((task or {}).get("id") or ""), _BASELINE_ESCALATED_MARKER)
    try:
        from src.domains.runtime.issues_center import mark_issue_manual_status
        out["pause"] = mark_issue_manual_status(repo_key, issue_num,
                                               "needs_human_baseline") or "no_change"
    except Exception as e:
        out["pause"] = "failed"
        log.warning(f"baseline escalation: pause failed issue=#{issue_num}: {e}")
    if repo_key:
        out["label"] = _mark_issue_needs_human_label(repo_key, issue_num)
    else:
        out["label"] = "no_repo"
    detail = " ".join(
        f"{k}={v}" for k, v in (struct or {}).items()
        if k in ("expected_baseline", "actual_head", "ahead", "behind", "reason",
                 "expected_baseline_tip") and v not in (None, ""))
    out["im"] = _notify_baseline_escalation(repo_key, issue_num, reason, count, threshold,
                                            detail)
    try:
        from src.domains.runtime.engine import repogit as _rg
        _rg.note_baseline_escalated()
    except Exception:
        pass
    out["escalated"] = True
    log.error(f"baseline_mismatch_escalated issue=#{issue_num} repo={repo_key or '-'} "
              f"reason={reason} count={count} threshold={threshold} "
              f"pause={out['pause']} label={out['label']} im={out['im']}")
    return out


_FAILURE_ALERTED_PREFIX = "FAILURE_ALERTED"


def _failure_alert_epoch(task: dict) -> str:
    task = task or {}
    seq = str(task.get("event_seq") or "").strip()
    if seq:
        return seq
    return str(task.get("id") or "").strip()


def _has_failure_alert_marker(task_id: str, marker: str) -> bool:
    try:
        for entry in _task_errors_json(task_id) or []:
            if isinstance(entry, dict) and str(entry.get("error_code") or "") == marker:
                return True
            if isinstance(entry, str) and marker in entry:
                return True
    except Exception:
        return False
    return False


def _terminal_failure_retry_count(task_id: str) -> int:
    try:
        from src.domains.runtime.engine.transient_retry import SUMMARY_ERROR_CODES
        retries = 0
        for entry in _task_errors_json(task_id) or []:
            if not isinstance(entry, dict):
                continue
            if entry.get("error_code") in SUMMARY_ERROR_CODES:
                try:
                    retries = max(retries, int(entry.get("attempts") or 0))
                except (TypeError, ValueError):
                    pass
        return retries
    except Exception:
        return 0


_FAILURE_ALERTED_MESSAGE = "terminal failure alert sent once"


def _claim_failure_alert_marker(task_id: str, marker: str) -> bool:
    if not task_id:
        return False
    needle = json.dumps(marker)
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
            row = c.fetchone()
            errs = []
            if row and row[0]:
                try:
                    errs = json.loads(row[0])
                    if not isinstance(errs, list):
                        errs = [str(errs)]
                except Exception:
                    errs = [str(row[0])]
            if any(isinstance(e, dict) and e.get("error_code") == marker for e in errs):
                return False
            errs.append({"error_code": marker, "message": _FAILURE_ALERTED_MESSAGE})
            errs = errs[:1] + errs[1:][-4:] if len(errs) > 5 else errs
            c.execute(
                "UPDATE agent_tasks SET errors=? WHERE id=? "
                "AND (errors IS NULL OR instr(errors, ?) = 0)",
                (json.dumps(errs), task_id, needle))
            claimed = int(getattr(c, "rowcount", 0) or 0) > 0
            _rt_db.commit()
        return claimed
    except Exception as e:
        log.warning(f"failure alert: claim marker failed task={task_id}: {e}")
        return False


def _release_failure_alert_marker(task_id: str, marker: str) -> None:
    if not task_id:
        return
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
            row = c.fetchone()
            if not row or not row[0]:
                return
            try:
                errs = json.loads(row[0])
                if not isinstance(errs, list):
                    errs = [str(errs)]
            except Exception:
                return
            kept = [e for e in errs
                    if not (isinstance(e, dict) and e.get("error_code") == marker)]
            if len(kept) == len(errs):
                return
            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                      (json.dumps(kept), task_id))
            _rt_db.commit()
    except Exception as e:
        log.warning(f"failure alert: release marker failed task={task_id}: {e}")


def _notify_terminal_failure(task_id: str, task: dict, error, exit_code,
                             error_code: str, terminal_status: str) -> dict:
    out = {"notified": False, "reason": ""}
    if terminal_status != "failed":
        out["reason"] = "non_failed"
        return out
    task = task or {}
    repo_key = str(task.get("repo_key") or "")
    ident = str(task.get("issue_id") or "").strip().lstrip("#")
    issue_num = int(ident) if ident.isdigit() else 0
    if not repo_key or not issue_num:
        out["reason"] = "no_issue"
        return out
    epoch = _failure_alert_epoch(task)
    marker = f"{_FAILURE_ALERTED_PREFIX}{epoch}"
    if _has_failure_alert_marker(task_id, marker):
        out["reason"] = "already_alerted"
        return out
    node = str(task.get("agent_type") or task.get("event_type") or "")
    try:
        from src.domains.runtime.pipeline.event_pipeline import get_agent_display_name
        node = get_agent_display_name(node) or node
    except Exception:
        pass
    reason = str(error or "").strip()
    retries = _terminal_failure_retry_count(task_id)
    url = ""
    try:
        from src.domains.runtime.handoff_guard import event_detail_url
        url = event_detail_url(task)
    except Exception:
        url = ""
    text_lines = ["任务在重试阶梯走完后仍失败（终态），请及时处理。", "",
                  f"Issue：#{issue_num}",
                  f"节点：{node or '—'}",
                  f"错误码：{error_code or '-'}",
                  f"已重试：{retries} 次"]
    if reason:
        text_lines.append(f"失败原因：{reason[:300]}")
    text = "\n".join(text_lines)
    fields = [("🧩 节点", node or "—"),
              ("🏷 错误码", str(error_code or "-")),
              ("🔁 已重试", f"{retries} 次"),
              ("❌ 失败原因", (reason or "—")[:120])]
    if not _claim_failure_alert_marker(task_id, marker):
        out["reason"] = "already_alerted"
        return out
    try:
        from src.domains.runtime.im import notify as im_notify
        uid, _conv, _title = im_notify._issue_owner(repo_key, issue_num)
        if uid:
            queued = bool(im_notify.notify_issue_event(
                repo_key, issue_num, "error", text, event_url=url, fields=fields,
                dedupe=False))
            out["reason"] = "issue_owner" if queued else "not_queued"
        else:
            res = im_notify.notify_repo_group(repo_key, "error", text,
                                              issue_number=issue_num,
                                              discriminator=f"error:{epoch}")
            queued = bool((res or {}).get("queued"))
            out["reason"] = ("repo_group" if queued
                             else str((res or {}).get("reason") or "no_target"))
            log.info(f"fail_task: no owner for {repo_key}#{issue_num}, "
                     f"fallback repo group notify reason={out['reason']}")
        if queued:
            out["notified"] = True
            return out
        _release_failure_alert_marker(task_id, marker)
        log.warning(f"fail_task: terminal failure notify not queued task={task_id} "
                    f"reason={out['reason']}")
        return out
    except Exception as e:
        _release_failure_alert_marker(task_id, marker)
        log.warning(f"fail_task: terminal failure notify failed task={task_id}: {e}")
        out["reason"] = "error"
        return out


def _note_capacity_failure(task, error: str = "", error_code: str = "") -> dict:
    rid = int((task or {}).get("runtime_id") or 0)
    if rid <= 0:
        return {}
    probe = f"{error or ''}\n{error_code or ''}"
    from src.kernel.workspace_errors import (
        CAPACITY_ERROR_CODES, capacity_errno_reason, is_capacity_error_code)
    label = capacity_errno_reason(probe)
    code_hit = str(error_code or "").strip()
    if not is_capacity_error_code(code_hit):
        code_hit = next((c for c in CAPACITY_ERROR_CODES if c in probe), "")
    if not label and not is_capacity_error_code(code_hit):
        return {}
    try:
        from src.domains.runtime.engine import backend_health as _bh_cap
        _reason = f"{_bh_cap.CAPACITY_REASON_PREFIX}{label or code_hit}: {probe.strip()[:240]}"
        out = _bh_cap.note_backend_failure(rid, _reason)
        if out:
            log.warning(
                f"Task {(task or {}).get('id') or '-'}: capacity failure "
                f"({label or code_hit}) -> runtime {rid} circuit-opened "
                f"cooldown={out.get('cooldown_seconds')}s "
                f"circuit_open_until={out.get('circuit_open_until')}")
        return out
    except Exception as _ce:
        log.warning(f"note capacity failure failed (runtime={rid}): {_ce}")
        return {}


def _fail_task_span(state):
    try:
        from src.kernel.otel import start_task_span
        _fin_span, _ = start_task_span(f"task {state.task_id} finish FAIL", {
            "task_id": state.task_id, "exit_code": state.exit_code,
            "outcome": "failed", "error_head": str(state.error or "")[:200],
        }, trace_context=(get_task(state.task_id) or {}).get("trace_context") or "")
        if _fin_span is not None:
            _fin_span.end()
    except Exception:
        pass


def _fail_task_load_and_guard(state):
    state.task = get_task(state.task_id)
    if state.task and state.task.get("status") == "cancelled":
        log.info(f"Task {state.task_id} already cancelled, skip fail_task (error={str(state.error)[:60]})")
        return _STAGE_STOP
    if state.task and state.task.get("status") == "completed":
        log.info(f"Task {state.task_id} already completed, skip fail_task (error={state.error[:60]})")
        return _STAGE_STOP
    if state.task and state.task.get("status") == "failed":
        log.info(f"Task {state.task_id} already failed, skip fail_task (error={str(state.error)[:60]})")
        return _STAGE_STOP
    if state.task and state.task.get("status") == TASK_TIMEOUT_FAILED:
        log.info(f"Task {state.task_id} already timeout_failed, skip fail_task (error={str(state.error)[:60]})")
        return _STAGE_STOP
    if state.task and state.task.get("status") == TASK_BLOCKED:
        log.info(f"Task {state.task_id} already blocked, skip fail_task (error={str(state.error)[:60]})")
        return _STAGE_STOP
    if state.task and state.task.get("status") == "queued":
        log.info(f"Task {state.task_id} already queued, skip late failed report "
                 f"(error={str(state.error)[:60]})")
        return _STAGE_STOP


def _fail_task_stale_report_guard(state):
    if state.task and state.task.get("event_seq"):
        try:
            with db_lock:
                c = _rt_db.cursor()
                c.execute("SELECT id, created_at FROM agent_tasks WHERE event_seq=?",
                          (state.task["event_seq"],))
                _sibs = c.fetchall() or []
            _mine = state.task.get("id") or state.task_id
            _mykey = _task_created_key(state.task.get("created_at"))
            _newer = ""
            for _sid, _sca in _sibs:
                if _sid == _mine:
                    continue
                if _task_created_key(_sca) > _mykey:
                    _newer = _sid
                    break
            if _newer:
                log.info(f"Stale fail report discarded: task {state.task_id} superseded by {_newer} "
                         f"(event_seq={state.task['event_seq']}); task/event state left intact")
                return _STAGE_STOP
        except Exception as e:
            log.warning(f"fail_task stale-report check failed: {e}")


def _fail_task_termination_redispatch(state):
    state.term_rd = None
    if state.task:
        try:
            from src.domains.runtime.engine import termination_redispatch as _trd
            _term_errors = list(state.task_errors or [])
            try:
                _persisted_errors = _task_errors_json(state.task_id) or []
                for _pe in _persisted_errors:
                    if _pe not in _term_errors:
                        _term_errors.append(_pe)
            except Exception as _pe:
                log.debug(f"fail_task: persisted errors lookup skipped {state.task_id}: {_pe}")
            state.term_rd = _trd.handle_task_failure(
                state.task_id, state.task, exit_code=state.exit_code,
                task_errors=_term_errors, result_text=state.result_show)
            if state.term_rd and state.term_rd.get("action") in (
                    _trd.ACTION_REQUEUED, _trd.ACTION_ALREADY):
                log.info(f"Task {state.task_id}: termination redispatch "
                         f"{state.term_rd.get('action')} (source="
                         f"{state.term_rd.get('entry', {}).get('termination_source')}), "
                         f"skip fail_task")
                return _STAGE_STOP
        except Exception as _tre:
            log.warning(f"fail_task: termination redispatch check failed {state.task_id}: {_tre}")
            state.term_rd = None


def _fail_task_backend_session_sandbox_retry(state):
    try:
        from src.domains.runtime.engine import backend_failover as _bf
        _fo = _bf.handle_task_failure(
            state.task_id, state.task, state.error, state.exit_code,
            error_kind=_bf.structured_empty_kind(state.task_errors),
            task_errors=state.task_errors)
        if _fo in ("requeued", "already_requeued"):
            log.info(f"Task {state.task_id}: backend unavailable → failover {_fo}, "
                     f"skip fail_task (exit={state.exit_code})")
            return _STAGE_STOP
    except Exception as _fe:
        log.warning(f"fail_task: backend failover check failed for {state.task_id}: {_fe}")
    try:
        from src.domains.runtime.engine import session_guard as _sg
        _so = _sg.handle_task_failure(state.task_id, state.task, state.error, state.exit_code)
        if _so in ("requeued", "already_requeued"):
            log.info(f"Task {state.task_id}: session channel failure → retry {_so} on another "
                     f"engine, skip fail_task (exit={state.exit_code})")
            return _STAGE_STOP
        if _so in ("observed", "exhausted"):
            log.info(f"Task {state.task_id}: session channel classified ({_so}), continuing fail path")
    except Exception as _se:
        log.warning(f"fail_task: session guard check failed for {state.task_id}: {_se}")
    try:
        from src.domains.runtime.engine import sandbox_setup_retry as _ssr
        _ss = _ssr.handle_task_failure(state.task_id, state.task, state.error, state.exit_code)
        if _ss == "scheduled":
            log.info(f"Task {state.task_id}: sandbox setup capacity failure scheduled for retry, "
                     f"skip fail_task (exit={state.exit_code})")
            return _STAGE_STOP
    except Exception as _sse:
        log.warning(f"fail_task: sandbox setup retry check failed for {state.task_id}: {_sse}")


def _fail_task_resource_and_transient_retry(state):
    try:
        from src.domains.runtime.agents.failure_info import failure_info_for_exit
        from src.domains.runtime.engine import sandbox_resource as _srf
        from src.domains.runtime.engine import sandbox_setup_retry as _ssr_sbx
        _sr_text = str(state.error or "")
        _is_setup_error = ("sandbox setup failed" in _sr_text.lower()
                           or bool(_ssr_sbx.parse_setup_reason(_sr_text)))
        if _is_setup_error:
            _sr = None
        else:
            _sr_info = failure_info_for_exit(
                [state.error] if state.error else None, _sr_text, state.exit_code)
            _sr = _srf.handle_task_failure(
                state.task_id, state.task, failure_info=_sr_info, error=_sr_text, exit_code=state.exit_code)
        if _sr in ("requeued", "already_requeued"):
            log.info(f"Task {state.task_id}: sandbox resource failure -> {_sr}, "
                     f"skip fail_task (exit={state.exit_code})")
            return _STAGE_STOP
    except Exception as _sre:
        log.warning(f"fail_task: sandbox resource check failed for {state.task_id}: {_sre}")
    try:
        from src.domains.runtime.engine import sandbox_setup_retry as _ssr_tr
        _error_text = str(state.error or "")
        _is_setup_error = ("sandbox setup failed" in _error_text.lower()
                           or bool(_ssr_tr.parse_setup_reason(_error_text)))
        if not _is_setup_error:
            from src.domains.runtime.engine.transient_retry import retry_transient_task
            if retry_transient_task(state.task_id, state.exit_code, _error_text,
                                    error_frames=state.task_errors):
                log.info(f"Task {state.task_id}: transient failure scheduled for retry, "
                         f"skip fail_task (exit={state.exit_code})")
                return _STAGE_STOP
    except Exception as _e:
        log.warning(f"fail_task: transient retry check failed for {state.task_id}: {_e}")


def _fail_task_blocked_status_and_span(state):
    state.terminal_status = "failed"
    try:
        from src.domains.runtime.engine.stall_observe import (
            classify_blocking_error, blocked_observe_enabled)
        if state.task and blocked_observe_enabled() and classify_blocking_error(
                state.error, exit_code=state.exit_code,
                phase=str(state.task.get("event_type") or state.task.get("agent_type") or ""),
                agent_type=str(state.task.get("agent_type") or ""),
                engine=str(state.task.get("engine_name_snapshot") or state.task.get("engine") or "")):
            state.terminal_status = TASK_BLOCKED
    except Exception as _bce:
        log.warning(f"fail_task: blocked classification failed task={state.task_id}: {_bce}")
    try:
        from src.kernel.otel import start_task_span
        _fin_span, _ = start_task_span(f"task {state.task_id} finish FAIL", {
            "task_id": state.task_id, "exit_code": state.exit_code,
            "outcome": "failed", "error_head": str(state.error or "")[:200],
        }, trace_context=(state.task or {}).get("trace_context") or "")
        if _fin_span is not None:
            _fin_span.end()
    except Exception:
        pass


def _fail_task_archive_and_summary(state):
    state.result_show = None
    state.archived_hint: dict = {}
    try:
        from src.kernel.repo_archive import (
            FAILURE_LAYER_EXECUTION_WRITE,
            REASON_ARCHIVED,
            REASON_PROJECT_NOT_FOUND,
            REPO_ARCHIVED,
            archive_failure_fields,
            build_error_payload,
            classify as _archive_reason,
        )
        _arch_parts = [str(state.error or "")]
        _structured_archive: dict = {}
        try:
            for _e in _task_errors_json(state.task_id) or []:
                if isinstance(_e, dict):
                    _arch_parts.append(str(_e.get("message") or ""))
                    if (str(_e.get("error_code") or "") == REPO_ARCHIVED
                            or bool(_e.get("repo_state_fault"))):
                        _structured_archive = _structured_archive or _e
                else:
                    _arch_parts.append(str(_e or ""))
        except Exception:
            pass
        _arch_text = "\n".join(p for p in _arch_parts if p)
        _structured_ec = str(state.error_code or "").strip()
        _has_structured = bool(_structured_archive) or _structured_ec == REPO_ARCHIVED
        _arch_reason = (str(_structured_archive.get("reason") or "")
                        or _archive_reason(404, _arch_text))
        if _arch_reason == REASON_PROJECT_NOT_FOUND and not _structured_archive:
            # 403 Project not found 属 upstream_repo_unavailable，
            # 不得被 的 404 归档兜底吞掉；仍保留真实 404 Project not found 的归档语义。
            try:
                from src.kernel.upstream_repo import classify as _up_cls_7713
                if _up_cls_7713(0, _arch_text) == "project_not_found":
                    _arch_reason = ""
            except Exception:  # noqa: BLE001 - 分类器不可用时保持既有语义
                pass
        if not _arch_reason and _has_structured:
            _arch_reason = REASON_ARCHIVED
        if _arch_reason:
            _arch_status = (404 if _arch_reason == REASON_PROJECT_NOT_FOUND else 403)
            state.archived_hint = build_error_payload(
                status_code=_arch_status,
                text=_arch_text, repo=(state.task or {}).get("repo_key") or "",
                layer=str(_structured_archive.get("failure_layer") or "")
                or FAILURE_LAYER_EXECUTION_WRITE,
                reason=_arch_reason,
                request_id=str(_structured_archive.get("request_id") or ""),
                failed_at=str(_structured_archive.get("failed_at") or ""))
            state.archived_hint.update(archive_failure_fields(state.archived_hint))
            try:
                from src.domains.runtime.engine.repo_archive_watch import observe_repo_archived
                observe_repo_archived(
                    (state.task or {}).get("repo_key") or "",
                    source="execution_fail", payload=state.archived_hint,
                    evidence=f"task={state.task_id}")
            except Exception as _oae:  # noqa: BLE001 - 观测失败不阻断判死
                log.warning(f"fail_task: repo_archive observe failed {state.task_id}: {_oae}")
    except Exception as _ae:  # noqa: BLE001 - 识别失败保持既有失败语义
        log.warning(f"fail_task: repo_archive detect failed {state.task_id}: {_ae}")
    # 上游仓库不可用（403 Project not found / VCS_ISSUE_MISSING）归一化，
    # 终态写入结构化诊断（repo_key / HTTP 状态 / VCS 错误码 / 台账不一致标志）与补丁降级通道。
    state.upstream_hint = {}
    try:
        from src.kernel.upstream_repo import (
            FAILURE_CATEGORY_UPSTREAM_REPO,
            FAILURE_LAYER_EXECUTION_WRITE,
            REASON_PROJECT_NOT_FOUND,
            UPSTREAM_REPO_UNAVAILABLE,
            build_error_payload as _build_upstream_payload,
            classify as _upstream_reason_fn,
            failure_enrichment,
        )
        from src.domains.runtime.vcs.upstream_repo_runtime import (
            observe_upstream_repo_unavailable,
        )
        _up_parts = [str(state.error or "")]
        _structured_up: dict = {}
        try:
            for _e in _task_errors_json(state.task_id) or []:
                if isinstance(_e, dict):
                    _up_parts.append(str(_e.get("message") or ""))
                    if (str(_e.get("error_code") or "") == UPSTREAM_REPO_UNAVAILABLE
                            or bool(_e.get("upstream_repo_unavailable"))
                            or str(_e.get("failure_category") or "")
                            == FAILURE_CATEGORY_UPSTREAM_REPO):
                        _structured_up = _structured_up or _e
                else:
                    _up_parts.append(str(_e or ""))
        except Exception:  # noqa: BLE001 - 历史错误读取失败不阻断归因
            pass
        _up_text = "\n".join(p for p in _up_parts if p)
        _up_vcs_code = str(_structured_up.get("vcs_error_code") or "")
        _up_reason = (str(_structured_up.get("reason") or "")
                      or _upstream_reason_fn(0, _up_text, _up_vcs_code))
        if not _up_reason and (
                bool(_structured_up)
                or str(state.error_code or "").strip() == UPSTREAM_REPO_UNAVAILABLE):
            _up_reason = REASON_PROJECT_NOT_FOUND
        if _up_reason:
            _up_status = (_structured_up.get("http_status")
                          or (404 if _up_reason == "vcs_issue_missing" else 403))
            _up_rk = str((state.task or {}).get("repo_key") or "")
            _up_issue = str((state.task or {}).get("issue_id") or "").lstrip("#")
            _up_wt = str((state.task or {}).get("cwd") or "")
            state.upstream_hint = _build_upstream_payload(
                status_code=_up_status, text=_up_text, repo_key=_up_rk,
                layer=str(_structured_up.get("failure_layer") or "")
                or FAILURE_LAYER_EXECUTION_WRITE,
                reason=_up_reason, vcs_error_code=_up_vcs_code,
                platform_issue_exists=_up_reason == "vcs_issue_missing",
                ledger_vcs_mismatch=_structured_up.get("ledger_vcs_mismatch"),
                request_id=str(_structured_up.get("request_id") or ""),
                failed_at=str(_structured_up.get("failed_at") or ""),
                issue_number=_up_issue, worktree_dir=_up_wt)
            state.upstream_hint.update(failure_enrichment(
                _up_text, error_code=UPSTREAM_REPO_UNAVAILABLE, reason=_up_reason,
                http_status=_up_status, vcs_error_code=_up_vcs_code,
                ledger_vcs_mismatch=state.upstream_hint.get("ledger_vcs_mismatch"),
                repo_key=_up_rk, failure_layer=state.upstream_hint.get("failure_layer") or "",
                request_id=str(_structured_up.get("request_id") or ""),
                failed_at=str(_structured_up.get("failed_at") or ""),
                issue_number=_up_issue, worktree_dir=_up_wt))
            state.upstream_hint["patch_delivery"] = _build_upstream_payload(
                status_code=_up_status, text=_up_text, repo_key=_up_rk,
                layer=state.upstream_hint.get("failure_layer") or "",
                reason=_up_reason, vcs_error_code=_up_vcs_code,
                platform_issue_exists=_up_reason == "vcs_issue_missing",
                ledger_vcs_mismatch=state.upstream_hint.get("ledger_vcs_mismatch"),
                issue_number=_up_issue, worktree_dir=_up_wt)["patch_delivery"]
            try:
                observe_upstream_repo_unavailable(
                    _up_rk, source="execution_fail", payload=state.upstream_hint,
                    evidence=f"task={state.task_id}")
            except Exception as _ooe:  # noqa: BLE001 - 观测失败不阻断判死
                log.warning(f"fail_task: upstream_repo observe failed {state.task_id}: {_ooe}")
    except Exception as _upe:  # noqa: BLE001 - 识别失败保持既有失败语义
        log.warning(f"fail_task: upstream_repo detect failed {state.task_id}: {_upe}")
    # 建箱容量类失败耗尽 → `retry_exhausted` 明确结论（带 reason/provider/次数）
    try:
        from src.domains.runtime.engine import sandbox_setup_retry as _ssr2
        _ssx = _ssr2.exhausted_summary(state.task_id)
        if _ssx:
            state.result_show = _ssx
    except Exception as _sxe:
        log.warning(f"fail_task: sandbox setup exhausted summary failed for {state.task_id}: {_sxe}")
    state.fail_error_class = ""
    if state.archived_hint and not state.result_show:
        state.result_show = (
            "仓库状态故障（repo_archived）：目标仓库当前不可写，本次并非代码交付失败。"
            f"{state.archived_hint.get('recovery') or ''} "
            f"request-id={state.archived_hint.get('request_id') or '-'}")
    if state.upstream_hint and not state.result_show:
        # 上游仓库不可用是不可恢复错误，明确终态并给出补丁降级通道。
        state.result_show = (
            "上游仓库不可用（upstream_repo_unavailable）："
            f"{state.upstream_hint.get('recovery') or ''} "
            f"repo_key={state.upstream_hint.get('repo_key') or '-'} "
            f"http_status={state.upstream_hint.get('http_status') or '-'} "
            f"vcs_error_code={state.upstream_hint.get('vcs_error_code') or '-'} "
            f"ledger_vcs_mismatch={bool(state.upstream_hint.get('ledger_vcs_mismatch'))}")
    if state.task and state.task.get("event_seq"):
        try:
            from src.domains.runtime.event_store import update_event_complete
            from src.api.event_archive import finalize_event_archive
            _retry_rec = {}
            try:
                from src.domains.runtime.engine.transient_retry import (
                    format_stream_failure_result, resolve_failure_retry_record)
                _retry_rec = resolve_failure_retry_record(
                    _task_errors_json(state.task_id))
                if _retry_rec:
                    state.fail_error_class = _retry_rec.get("error_class") or ""
                    _mf = {}
                    _elapsed_ms = _task_elapsed_ms(state.task)
                    try:
                        from src.domains.runtime.engine.model_failure import (
                            classify_model_failure, log_failure)
                        _mf = classify_model_failure(
                            (_retry_rec.get("reason") or "") + " " + str(state.error or ""), state.exit_code)
                        log_failure(
                            _mf, session_id=str(state.task.get("agent_session_id") or state.task_id),
                            model=str(state.task.get("engine_name_snapshot") or state.task.get("runtime_name") or ""),
                            elapsed_ms=_elapsed_ms,
                            attempts=_retry_rec.get("attempts") or 0,
                            source="fail_task")
                    except Exception as _mfe:
                        log.warning(f"fail_task: model failure classify failed for {state.task_id}: {_mfe}")
                    state.result_show = format_stream_failure_result(
                        state.fail_error_class, _retry_rec.get("attempts") or 0,
                        _retry_rec.get("max") or 0, _retry_rec.get("reason") or "",
                        exit_code=state.exit_code, errors=[str(state.error or "")],
                        category=_mf.get("category") or "",
                        upstream_status=_mf.get("upstream_status"),
                        elapsed_ms=_elapsed_ms,
                        model=str(state.task.get("engine_name_snapshot") or state.task.get("runtime_name") or ""))
            except Exception as _fe:
                log.warning(f"fail_task: failure summary build failed for {state.task_id}: {_fe}")
            finalize_event_archive(state.task["repo_key"], state.task["event_seq"], "failed",
                                   state.exit_code, None, None,
                                   tokens=[_get_task_token(state.task)],
                                   issue_num_hint=state.task.get("issue_id") or "")
            from src.domains.runtime.agents.failure_info import failure_info_for_exit
            _fail_full = state.result_show if state.result_show is not None else (state.error or "")
            from src.domains.runtime.engine.repogit import (
                parse_baseline_error_text as _parse_bl_text,
            )
            if _parse_bl_text(str(state.error or "")):
                _fail_msg = str(state.error or "")
            else:
                _fail_msg = (_fail_full or "")[:200]
            _fail_evidence = [state.error] if state.error else []
            if state.error_code:
                _fail_evidence.append({
                    "error_code": str(state.error_code), "message": str(state.error or "")})
            if state.archived_hint:
                from src.kernel.repo_archive import archive_failure_fields
                _fail_evidence.append({
                    **archive_failure_fields(state.archived_hint),
                    "message": str(state.error or "")[:800],
                })
            if state.upstream_hint:
                # 上游不可用证据随失败上报进入归因链（结构化诊断完整保留）。
                _fail_evidence.append({
                    **{k: state.upstream_hint.get(k) for k in (
                        "error_type", "error_code", "reason", "http_status",
                        "vcs_error_code", "ledger_vcs_mismatch",
                        "upstream_repo_unavailable", "failure_category",
                        "repo_state_fault", "failure_layer", "retryable",
                        "repo_key", "request_id", "failed_at", "recovery",
                        "patch_delivery") if state.upstream_hint.get(k) is not None},
                    "message": str(state.error or "")[:800],
                })
            # worker 显式上报的 error_code 写入 failure_info，
            # events detail 可区分 LLM_CRED_MISSING 与 ENV_ASSEMBLY_*。
            _frame_errors = list(state.task_errors or [])
            try:
                for _pe in (_task_errors_json(state.task_id) or []):
                    if _pe not in _frame_errors:
                        _frame_errors.append(_pe)
            except Exception as _pe_e:
                log.debug(f"fail_task: persisted frame errors skipped {state.task_id}: {_pe_e}")
            _fail_info = failure_info_for_exit(_fail_evidence or None,
                                               _fail_full, state.exit_code,
                                               error_class=state.fail_error_class,
                                               error_frames=_frame_errors)
            try:
                from src.domains.runtime.engine.transient_retry import attach_retry_context
                attach_retry_context(_fail_info, _retry_rec)
            except Exception as _rce:
                log.warning(f"fail_task: attach retry context failed for {state.task_id}: {_rce}")
            if isinstance(state.term_rd, dict) and state.term_rd.get("attribution"):
                from src.domains.runtime.agents.failure_info import apply_termination_attribution
                _fail_info = apply_termination_attribution(
                    _fail_info, state.term_rd["attribution"])
            if state.error_code and not state.archived_hint:
                _fail_info["error_code"] = str(state.error_code)[:120]
            if state.archived_hint:
                _fail_info.update(archive_failure_fields(state.archived_hint))
                _fail_info.update({"phase": "execution", "phase_label": "执行阶段"})
            if state.upstream_hint:
                # 上游仓库不可用优先，保留结构化诊断与补丁通道字段。
                _fail_info.update({
                    k: state.upstream_hint.get(k) for k in (
                        "error_type", "error_code", "reason", "http_status",
                        "vcs_error_code", "ledger_vcs_mismatch",
                        "upstream_repo_unavailable", "failure_category",
                        "repo_state_fault", "failure_layer", "retryable",
                        "repo_key", "request_id", "failed_at", "recovery",
                        "patch_delivery") if state.upstream_hint.get(k) is not None
                })
                _fail_info.update({"phase": "execution", "phase_label": "执行阶段"})
            # 失败终态也要带上最后已知事件（状态/seq）与原始 task/event
            # 关联，与补偿路径同口径，详情可直接定位原始回报与关联记录。
            try:
                from src.domains.runtime.agents.failure_info import attach_failure_context
                from src.domains.runtime.db_read import runtime_read
                with runtime_read(_rt_db) as c:
                    _prev_ev = c.execute(
                        "SELECT status FROM events WHERE seq=?",
                        (state.task["event_seq"],)).fetchone()
                attach_failure_context(
                    _fail_info,
                    last_known_event={"status": (_prev_ev[0] if _prev_ev else ""),
                                      "seq": state.task["event_seq"]},
                    original_task_id=state.task_id,
                    original_event_seq=state.task["event_seq"])
            except Exception as _ctx_e:
                log.debug(f"fail_task: attach failure context failed {state.task_id}: {_ctx_e}")
            update_event_complete(
                state.task["event_seq"], "failed", exit_code=state.exit_code,
                completed_at=datetime.now(timezone.utc).isoformat(),
                result=_fail_msg, task_id=state.task_id,
                failure_info=_merge_engine_anomaly_summary(_fail_info, state.task_errors),
                repo_key=state.task.get("repo_key") or "",
                issue_id=state.task.get("issue_id") or "")
        except Exception as e:
            log.warning(f"fail_task finalize failed: {e}")


def _fail_task_skill_mismatch_converge(state):
    try:
        from src.domains.runtime.engine.skill_mismatch_converge import (
            converge_skill_mismatch_failure, is_skill_mismatch_reason)
        if state.task and is_skill_mismatch_reason(str(state.error or "")):
            converge_skill_mismatch_failure(
                state.task.get("repo_key") or "", state.task.get("issue_id") or "",
                int(state.task.get("event_seq") or 0), str(state.error or ""),
                diag={"code": "skill_mismatch",
                      "agent_type": state.task.get("agent_type") or "",
                      "reason": str(state.error or "")[:300],
                      "missing_files": []},
                agent_type=state.task.get("agent_type") or "")
    except Exception as _cmce:
        log.warning(f"fail_task: skill_mismatch converge failed task={state.task_id}: {_cmce}")


def _classify_state_failure_layer(state, errors=None):
    try:
        from src.domains.runtime.engine.failure_layers import (
            classify_task_failure_layer as _classify_failure_layer)
        if errors is None:
            errors = getattr(state, "task_errors", None) or []
        return _classify_failure_layer(
            str(getattr(state, "error_code", "") or ""),
            str(getattr(state, "error", "") or ""),
            errors)
    except Exception as _fl_exc:
        log.warning(f"fail_task: classify failure layer skipped: {_fl_exc}")
        return ""


def _dedupe_failure_entries(entries):
    _out = []
    _seen = set()
    for _entry in entries:
        if _entry in (None, "", []):
            continue
        try:
            _key = json.dumps(_entry, sort_keys=True, ensure_ascii=False)
        except Exception:
            _key = repr(_entry)
        if _key in _seen:
            continue
        _seen.add(_key)
        _out.append(_entry)
    return _out


def _fail_task_errors_and_status_update(state):
    state.err_log, state.err_struct = _format_failure_error(state.error)
    _failure_layer = _classify_state_failure_layer(state)
    _started_at = str((state.task or {}).get("started_at") or "").strip()
    _new_err = str(state.error) if state.error else ""
    if state.err_struct is not None:
        _new_err = {"error_code": "WORKSPACE_BASELINE_MISMATCH",
                    "message": state.err_log}
        _new_err.update(state.err_struct)
    elif state.archived_hint:
        from src.kernel.repo_archive import archive_failure_fields
        _new_err = {
            **archive_failure_fields(state.archived_hint),
            "message": state.err_log,
            "repo": state.archived_hint.get("repo") or (state.task or {}).get("repo_key") or "",
        }
        if state.error_code:
            _new_err["worker_error_code"] = str(state.error_code)
    elif state.upstream_hint:
        # 上游仓库不可用入库为结构化 errors 条目，保留诊断与补丁通道。
        _new_err = {
            **{k: state.upstream_hint.get(k) for k in (
                "error_type", "error_code", "reason", "http_status",
                "vcs_error_code", "ledger_vcs_mismatch",
                "upstream_repo_unavailable", "failure_category",
                "repo_state_fault", "failure_layer", "retryable",
                "repo_key", "request_id", "failed_at", "recovery",
                "patch_delivery") if state.upstream_hint.get(k) is not None},
            "message": state.err_log,
            "repo": state.upstream_hint.get("repo") or (state.task or {}).get("repo_key") or "",
        }
        if state.error_code:
            _new_err["worker_error_code"] = str(state.error_code)
    elif state.error_code:
        # 无结构化异常对象时，worker 显式上报的 error_code 升级为
        # 结构化 errors 条目（与 TRANSIENT_RETRY_* 同构，可按 error_code 检索）。
        _new_err = {"error_code": str(state.error_code), "message": state.err_log}
    from src.domains.runtime.agents.failure_info import (
        SESSION_PHASE, SESSION_START_FAILURE_CODES, redact_failure_text)
    if (isinstance(_new_err, dict)
            and str(_new_err.get("error_code") or "").strip().lower()
            in SESSION_START_FAILURE_CODES):
        _session_code = str(_new_err.get("error_code") or "").strip().lower()
        _new_err.setdefault("phase", SESSION_PHASE)
        _new_err.setdefault("reason", _session_code)
        _new_err["message"] = redact_failure_text(
            _new_err.get("message") or state.err_log)
        if _started_at:
            _new_err.setdefault("started_at", _started_at)
    # 信号终止归因与重派判定落 agent_tasks.errors（只新增结构化条目）。
    _term_extra = []
    try:
        from src.domains.runtime.agents.termination_attribution import (
            attribution_entry, extract_attribution)
        _term_attr = extract_attribution(state.task_errors)
        if not _term_attr and isinstance(state.term_rd, dict):
            _term_attr = state.term_rd.get("attribution")
        if _term_attr:
            _entry = attribution_entry(_term_attr)
            if _entry:
                _term_extra.append(_entry)
    except Exception:
        pass
    if isinstance(state.term_rd, dict) and state.term_rd.get("entry"):
        _term_extra.append(state.term_rd["entry"])
    try:
        from src.domains.runtime.agents.failure_info import engine_anomaly_task_entry
        _engine_entry = engine_anomaly_task_entry(state.task_errors)
        if _engine_entry:
            _term_extra.append(_engine_entry)
    except (ImportError, AttributeError, RuntimeError, TypeError, ValueError) as _eae:
        log.debug(f"_fail_task_errors_and_status_update: engine anomaly entry skipped: {_eae}")
    except Exception as _eae:
        log.warning(
            f"_fail_task_errors_and_status_update: engine anomaly entry unexpected "
            f"failure type={_eae.__class__.__name__}: {_eae}")
    if isinstance(_new_err, dict) and _failure_layer:
        _new_err.setdefault("failure_layer", _failure_layer)
    _incoming = []
    for _e in (getattr(state, "task_errors", None) or []):
        if _e in (None, "", []):
            continue
        if isinstance(_e, dict):
            _e = dict(_e)
            if _failure_layer:
                _e.setdefault("failure_layer", _failure_layer)
        _incoming.append(_e)
    _fail_errors = json.dumps(
        _term_extra + ([_new_err] if _new_err else []) + _incoming)
    try:
        _prior = _task_errors_json(state.task_id)
        if _prior:
            _prior_in = []
            for _e in _prior:
                if _e == _new_err or _e == str(state.error):
                    continue
                if isinstance(_e, dict):
                    _e = dict(_e)
                    if _failure_layer:
                        _e.setdefault("failure_layer", _failure_layer)
                _prior_in.append(_e)
            _merged = (_term_extra + ([_new_err] if _new_err else [])
                       + _incoming + _prior_in)
            _merged = _dedupe_failure_entries(_merged)
            _fail_errors = json.dumps(_merged[:5])
    except Exception as _swallow_e:
        log.warning(f"_fail_task_errors_and_status_update: swallowed exception: {_swallow_e}")
        _record_swallowed("service._fail_task_errors_and_status_update")
    _result_text_write = (state.result_show if state.result_show is not None else "") \
        or state.err_log
    _category_kw = {}
    try:
        from src.domains.runtime.engine.failure_accounting import (
            PLATFORM_ENVIRONMENT_FAILURE_CATEGORY as _plat_env_cat,
            is_platform_environment_failure as _is_plat_env_failure,
        )
        if _is_plat_env_failure(error_code=str(state.error_code or ""),
                                errors=_fail_errors):
            _category_kw["failure_category"] = _plat_env_cat
    except Exception as _cate:  # noqa: BLE001 - 归因失败不阻断失败落库
        log.warning(f"_fail_task_errors_and_status_update: failure category skipped: {_cate}")
        _category_kw = {}
    try:
        _cap_parts = [str(state.error or ""), str(state.error_code or "")]
        if isinstance(_new_err, dict):
            _cap_parts.extend([str(_new_err.get("error_code") or ""),
                               str(_new_err.get("message") or "")])
        elif _new_err:
            _cap_parts.append(str(_new_err))
        for _e in _task_errors_json(state.task_id) or []:
            if isinstance(_e, dict):
                _cap_parts.extend([str(_e.get("error_code") or ""),
                                   str(_e.get("message") or "")])
            elif _e:
                _cap_parts.append(str(_e))
        _note_capacity_failure(
            state.task, error="\n".join(p for p in _cap_parts if p), error_code=state.error_code)
    except Exception as _cpe:
        log.warning(f"fail_task: capacity probe failed {state.task_id}: {_cpe}")
    update_task_status(state.task_id, state.terminal_status, exit_code=state.exit_code,
                       result_text=_result_text_write,
                       errors=_fail_errors, **_category_kw)


def _fail_task_token_expiry_prepare(state):
    state.token_expiry_ctx = None
    _err_str = str(state.error or "")
    _task_token = _get_task_token(state.task) if state.task else ""
    if not _task_token and state.task:
        _rk = state.task.get("repo_key") or ""
        if _rk:
            try:
                with db_lock:
                    c = _rt_db.cursor()
                    c.execute("SELECT errors FROM agent_tasks WHERE id=?", (state.task_id,))
                    _row = c.fetchone()
                    _existing_errors = []
                    if _row and _row[0]:
                        try:
                            _existing_errors = json.loads(_row[0])
                            if not isinstance(_existing_errors, list):
                                _existing_errors = [str(_existing_errors)]
                        except (json.JSONDecodeError, TypeError):
                            _existing_errors = [str(_row[0])]
                    _already_has_code = any(
                        isinstance(e, dict) and e.get("error_code") == "NO_TOKEN_AVAILABLE"
                        for e in _existing_errors
                    )
                    if not _already_has_code:
                        _existing_errors.append({
                            "error_code": "NO_TOKEN_AVAILABLE",
                            "message": _R16_ERROR_MESSAGES["NO_TOKEN_AVAILABLE"],
                            "rebind_url": "/#settings",
                        })
                        _existing_errors = _existing_errors[:1] + _existing_errors[1:][-4:] if len(_existing_errors) > 5 else _existing_errors
                        c.execute("UPDATE agent_tasks SET errors=? WHERE id=?", (json.dumps(_existing_errors), state.task_id))
                        _rt_db.commit()
            except Exception as _swallow_e:
                log.warning(f"_fail_task_token_expiry_prepare: swallowed exception: {_swallow_e}")
                _record_swallowed("service._fail_task_token_expiry_prepare")
    state.is_401 = state.exit_code < 0 and is_auth_401_error(_err_str)
    if state.is_401 and state.task:
        _rk = state.task.get("repo_key") or ""
        if _rk:
            from src.kernel.token_resolver import TokenResolver
            from src.domains.mgmt.public import create_provider_from_repo_key
            _provider = create_provider_from_repo_key(_rk)
            _resolver = TokenResolver(_provider)
            _error_code = _resolver.detect_and_mark_expired(_rk)

            if _error_code:
                _expired_provider = _provider.provider_name
                _issue_id = state.task.get("issue_id") or ""
                _comment_token = ""

                def _global_comment() -> str:
                    try:
                        from src.domains.mgmt.public import get_global_bot_token_for

                        return get_global_bot_token_for(_expired_provider) or ""
                    except Exception as _gce:
                        log.warning(f"fail_task: global comment token unavailable: {_gce}")
                        return ""

                try:
                    from src.kernel.token_resolver import create_action_handler
                    _resolve_result = _resolver.resolve_config_level(_rk)
                    _resolve_result.issue_id = _issue_id
                    _handler = create_action_handler(_resolve_result)
                    if _handler:
                        _comment_token = _handler.get_comment_token(_resolve_result) or ""
                    else:
                        _comment_token = _global_comment()
                except Exception as _cte:
                    log.warning(f"fail_task: handler.get_comment_token failed: {_cte}")
                    _comment_token = _global_comment()
                    if not _comment_token:
                        _comment_token = _get_task_token(state.task) or ""

                _token_expired_err = {
                    "error_code": _error_code,
                    "message": _R16_ERROR_MESSAGES.get(_error_code, "token expired or revoked"),
                    "provider": _expired_provider,
                    "rebind_url": "/#account",
                }
                try:
                    with db_lock:
                        c = _rt_db.cursor()
                        c.execute("SELECT errors FROM agent_tasks WHERE id=?", (state.task_id,))
                        _row = c.fetchone()
                        _existing_errors = []
                        if _row and _row[0]:
                            try:
                                _existing_errors = json.loads(_row[0])
                                if not isinstance(_existing_errors, list):
                                    _existing_errors = [str(_existing_errors)]
                            except (json.JSONDecodeError, TypeError):
                                _existing_errors = [str(_row[0])]
                        _already_has_code = any(
                            isinstance(e, dict) and e.get("error_code") == _error_code
                            for e in _existing_errors
                        )
                        if not _already_has_code:
                            _existing_errors.append(_token_expired_err)
                            _existing_errors = _existing_errors[:1] + _existing_errors[1:][-4:] if len(_existing_errors) > 5 else _existing_errors
                            _err_obj = json.dumps(_existing_errors)
                            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?", (_err_obj, state.task_id))
                            _rt_db.commit()
                except Exception as _swallow_e:
                    log.warning(f"_fail_task_token_expiry_prepare: swallowed exception: {_swallow_e}")
                    _record_swallowed("service._fail_task_token_expiry_prepare")
                state.token_expiry_ctx = (_rk, _issue_id, _resolver, _comment_token)
    return state.token_expiry_ctx


def _fail_task_token_expiry_notify(state):
    _rk, _issue_id, _resolver, _comment_token = state.token_expiry_ctx
    if _issue_id and _comment_token:
        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_issue, _issue_num_from
        from src.kernel.repo_key import from_repo_key
        _issue_num = _issue_num_from(_issue_id)
        _repo = from_repo_key(_rk) or state.task.get("account") or ""
        if _issue_num and _repo:
            from src.domains.runtime.vcs.platform_card import display_name_for_repo_key
            _pName = display_name_for_repo_key(_rk)
            _msg = (
                f"<!-- grape-auto-comment -->\n"
                f"⚠️ {_pName} Token 已过期或被撤销，本次任务未能完成。"
                f"请在设置页重新绑定 {_pName} Token 后重试。"
            )
            _already_notified = False
            try:
                _comments = _fetch_issue_comments(
                    _rk, _repo, _issue_num, _comment_token
                )
                _already_notified = any(
                    "Token 已过期" in (_c.get("body") or "")
                    for _c in (_comments or [])
                    if isinstance(_c, dict)
                )
            except Exception:
                pass
            if not _already_notified:
                try:
                    from src.kernel.token_resolver import create_action_handler
                    _resolve_r = _resolver.resolve_config_level(_rk)
                    _resolve_r.issue_id = _issue_id
                    _h = create_action_handler(_resolve_r)
                    if _h:
                        _ok = _h.post_issue_comment(_rk, _issue_num, _msg, _resolve_r, state.task.get("agent_type") or "agent")
                        if not _ok:
                            raise RuntimeError("handler.post_issue_comment returned False")
                    else:
                        _post_result_to_issue(
                            _repo, _issue_num, _msg, _comment_token,
                            state.task.get("agent_type") or "", _rk,
                            agent_result=False, task_id=state.task_id,
                            seq=state.task.get("event_seq"),
                        )
                except Exception as _pe:
                    log.warning(f"fail_task: R10 issue comment post failed: {_pe}")
                    try:
                        with db_lock:
                            c = _rt_db.cursor()
                            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (state.task_id,))
                            _row2 = c.fetchone()
                            _errs2 = []
                            if _row2 and _row2[0]:
                                try:
                                    _errs2 = json.loads(_row2[0])
                                    if not isinstance(_errs2, list):
                                        _errs2 = [str(_errs2)]
                                except (json.JSONDecodeError, TypeError):
                                    _errs2 = [str(_row2[0])]
                            _has_cpf = any(isinstance(e, dict) and e.get("error_code") == "COMMENT_POST_FAILED" for e in _errs2)
                            if not _has_cpf:
                                _errs2.append({
                                    "error_code": "COMMENT_POST_FAILED",
                                    "message": "failed to post comment to issue (token expired or no permission)",
                                })
                                _errs2 = _errs2[:1] + _errs2[1:][-4:] if len(_errs2) > 5 else _errs2
                                c.execute("UPDATE agent_tasks SET errors=? WHERE id=?", (json.dumps(_errs2), state.task_id))
                                _rt_db.commit()
                    except Exception as _swallow_e:
                        log.warning(f"_fail_task_token_expiry_notify: swallowed exception: {_swallow_e}")
                        _record_swallowed("service._fail_task_token_expiry_notify")

def _fail_task_token_expiry_check(state):
    state.is_401 = False
    try:
        _token_ctx = _fail_task_token_expiry_prepare(state)
        if _token_ctx is not None:
            _fail_task_token_expiry_notify(state)
    except Exception as _e:
        log.warning(f"fail_task: R10/R16 token expiry check failed: {_e}")


def _fail_task_no_token_and_session_check(state):
    if state.task and not state.is_401:
        try:
            _rk = state.task.get("repo_key") or ""
            if _rk:
                from src.kernel.token_resolver import TokenResolver
                from src.domains.mgmt.public import create_provider_from_repo_key
                _provider = create_provider_from_repo_key(_rk)
                _resolver = TokenResolver(_provider)
                _has_token = _resolver.get_token(_rk)
                if not _has_token:
                    _no_token_err = {
                        "error_code": "NO_TOKEN_AVAILABLE",
                        "message": _R16_ERROR_MESSAGES["NO_TOKEN_AVAILABLE"],
                        "rebind_url": "/#settings",
                    }
                    try:
                        with db_lock:
                            c = _rt_db.cursor()
                            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (state.task_id,))
                            _row = c.fetchone()
                            _existing_errors = []
                            if _row and _row[0]:
                                try:
                                    _existing_errors = json.loads(_row[0])
                                    if not isinstance(_existing_errors, list):
                                        _existing_errors = [str(_existing_errors)]
                                except (json.JSONDecodeError, TypeError):
                                    _existing_errors = [str(_row[0])]
                            _already_has_code = any(
                                isinstance(e, dict) and e.get("error_code") == "NO_TOKEN_AVAILABLE"
                                for e in _existing_errors
                            )
                            if not _already_has_code:
                                _existing_errors.append(_no_token_err)
                                _existing_errors = _existing_errors[:1] + _existing_errors[1:][-4:] if len(_existing_errors) > 5 else _existing_errors
                                _err_obj = json.dumps(_existing_errors)
                                c.execute("UPDATE agent_tasks SET errors=? WHERE id=?", (_err_obj, state.task_id))
                                _rt_db.commit()
                    except Exception as _swallow_e:
                        log.warning(f"_fail_task_no_token_and_session_check: swallowed exception: {_swallow_e}")
                        _record_swallowed("service._fail_task_no_token_and_session_check")
        except Exception as _e:
            log.warning(f"fail_task: R16.6 no-token check failed: {_e}")
    _isid = (state.task or {}).get("issue_session_id") or ""
    if _isid and state.exit_code < 0:
        try:
            with db_lock:
                c = _rt_db.cursor()
                c.execute(
                    "SELECT exit_code FROM agent_tasks WHERE issue_session_id=? ORDER BY created_at DESC LIMIT 3",
                    (_isid,))
                rows = c.fetchall()
                if len(rows) >= 3 and all((r[0] or 0) < 0 for r in rows):
                    from src.api.session_store import update_issue_session
                    update_issue_session(_isid, runtime_session_id="", session_engine="")
                    log.info(f"fail_task: dead session detected (consecutive failures), cleared runtime_session_id for {_isid}")
        except Exception as e:
            log.warning(f"fail_task session check failed: {e}")


def _fail_task_terminal_log_and_baseline(state):
    state.ft = get_task(state.task_id) or {}
    _failure_layer = _classify_state_failure_layer(state)
    log.warning(f"Task failed: {state.task_id} agent={state.ft.get('agent_type', '')} repo={state.ft.get('repo_key', '')} issue={state.ft.get('issue_id', '') or '-'} skill={state.ft.get('skill', '')} exit={state.exit_code} outcome={state.terminal_status} failure_layer={_failure_layer} err={state.err_log}")
    if state.err_struct:
        try:
            _repeat = _record_baseline_failure(
                state.err_struct.get("issue"), state.err_struct.get("reason"), task_id=state.task_id,
                repo_key=str((state.task or {}).get("repo_key") or ""),
                error_type="WORKSPACE_BASELINE_MISMATCH")
            if _repeat.get("triggered"):
                _first_iso = datetime.fromtimestamp(
                    _repeat["first_at"], timezone.utc).isoformat()
                _last_iso = datetime.fromtimestamp(
                    _repeat["last_at"], timezone.utc).isoformat()
                log.error(
                    "baseline_mismatch_repeat issue=#{} reason={} count={} threshold={} "
                    "window_s={:.0f} first_at={} last_at={} path={} expected_baseline={} "
                    "actual_head={} ahead={} behind={} requested_baseline={} "
                    "expected_baseline_tip={} deduped={}".format(
                        _repeat.get("issue"), _repeat.get("reason"),
                        _repeat.get("count"), _repeat.get("threshold"),
                        _repeat.get("window_seconds") or 0, _first_iso, _last_iso,
                        state.err_struct.get("path", ""),
                        state.err_struct.get("expected_baseline", ""),
                        state.err_struct.get("actual_head", ""),
                        state.err_struct.get("ahead", ""),
                        state.err_struct.get("behind", ""),
                        state.err_struct.get("requested_baseline", ""),
                        state.err_struct.get("expected_baseline_tip", ""),
                        _repeat.get("deduped")))
            if _repeat.get("escalate") and _baseline_escalate_enabled():
                _esc = _escalate_baseline_issue(state.task, state.err_struct, _repeat)
                if _esc.get("escalated"):
                    log.info(f"Task {state.task_id} baseline escalation applied "
                             f"issue=#{state.err_struct.get('issue')} "
                             f"pause={_esc.get('pause')} label={_esc.get('label')} "
                             f"im={_esc.get('im')}")
        except Exception as _re:
            log.warning(f"fail_task: baseline repeat alert failed: {_re}")


def _fail_task_observability_and_notify(state):
    _failure_layer = ""
    _anomaly = "none"
    _obs_errors = []
    try:
        from src.domains.runtime.engine.failure_layers import detect_failure_anomaly
        _obs_errors = _dedupe_failure_entries(
            list(getattr(state, "task_errors", None) or [])
            + list(_task_errors_json(state.task_id) or []))
        _failure_layer = _classify_state_failure_layer(state, _obs_errors)
        _anomaly = detect_failure_anomaly(
            _failure_layer, str(state.error_code or ""), str(state.error or ""),
            _obs_errors)
        from src.domains.insight.public import record_task_failure_layer
        record_task_failure_layer(_failure_layer, _anomaly)
    except Exception as _obs_exc:
        log.warning(f"fail_task: failure layer metrics skipped: {_obs_exc}")
    try:
        if (_failure_layer == "model_waf"
                or str(state.error_code or "").upper() == "LLM_WAF_BLOCKED"):
            from src.kernel.waf_blocked_metrics import record_waf_blocked
            from src.domains.runtime.engine.model_failure import detect_cloudwaf_block
            for _cand in ([str(state.error or ""), str(state.error_code or "")]
                          + [str((e or {}).get("message") if isinstance(e, dict) else e)
                             for e in _obs_errors]):
                _waf_hit = detect_cloudwaf_block(_cand[:2000])
                if _waf_hit.get("blocked"):
                    record_waf_blocked(418, "llm_proxy", task_id=state.task_id,
                                       hint=_waf_hit.get("event_id") or "")
                    break
    except Exception as _waf_exc:
        log.warning(f"fail_task: waf metric skipped: {_waf_exc}")
    try:
        from src.domains.insight.public import record_task_terminal, record_task_failed
        _run_s = -1
        _total_s = -1
        if state.task:
            _now = datetime.now(timezone.utc)
            if state.task.get("started_at"):
                try:
                    _run_s = (_now - datetime.fromisoformat(state.task["started_at"])).total_seconds()
                except Exception:
                    pass
            if state.task.get("created_at"):
                try:
                    _total_s = (_now - datetime.fromisoformat(state.task["created_at"])).total_seconds()
                except Exception:
                    pass
            record_task_terminal(state.task_id, state.task.get("event_type") or state.task.get("agent_type") or "other",
                                 state.task.get("runtime_id", 0), state.terminal_status, _run_s, _total_s)
            record_task_failed(state.task_id, state.task.get("event_type") or state.task.get("agent_type") or "other",
                               state.task.get("runtime_id", 0), str(state.error)[:200])
    except Exception:
        pass
    try:
        from src.domains.insight import public as _obs_public
        _obs_public.emit_event(f"task:{state.terminal_status}", task_id=state.task_id,
                               payload={"exit_code": state.exit_code,
                                        "error": str(state.error)[:200],
                                        "failure_layer": _failure_layer,
                                        "failure_anomaly": _anomaly})
    except Exception:
        pass
    try:
        from src.domains.runtime.engine.stall_observe import maybe_handle_blocked_failure
        maybe_handle_blocked_failure(state.task_id, state.task, state.error, state.exit_code)
    except Exception as _boe:
        log.warning(f"fail_task: blocked observability failed task={state.task_id}: {_boe}")
    try:
        _tf = _notify_terminal_failure(state.task_id, state.ft, state.error, state.exit_code, state.error_code,
                                       state.terminal_status)
        if _tf.get("notified"):
            log.info(f"fail_task: terminal failure notified task={state.task_id} "
                     f"reason={_tf.get('reason')}")
    except Exception as _tne:
        log.warning(f"fail_task: terminal failure notify failed task={state.task_id}: {_tne}")



FAIL_TASK_STAGE_FUNCS = (
    _fail_task_span,
    _fail_task_load_and_guard,
    _fail_task_stale_report_guard,
    _fail_task_termination_redispatch,
    _fail_task_backend_session_sandbox_retry,
    _fail_task_resource_and_transient_retry,
    _fail_task_blocked_status_and_span,
    _fail_task_archive_and_summary,
    _fail_task_skill_mismatch_converge,
    _fail_task_errors_and_status_update,
    _fail_task_token_expiry_check,
    _fail_task_no_token_and_session_check,
    _fail_task_terminal_log_and_baseline,
    _fail_task_observability_and_notify,
)

FAIL_TASK_STAGE_HELPERS = (
    _fail_task_token_expiry_prepare,
    _fail_task_token_expiry_notify,
)


_FAIL_TASK_ANNOTATIONS = dict(
    task_id=str,
    error=object,
    exit_code=int,
    error_code=str,
    task_errors=list | None,
    task=dict | None,
    term_rd=object,
    terminal_status=str | None,
    result_show=str | None,
    archived_hint=dict | None,
    upstream_hint=dict | None,
    fail_error_class=str | None,
    err_log=str | None,
    err_struct=dict | None,
    is_401=bool | None,
    ft=dict | None,
    token_expiry_ctx=tuple | None,
)

class FailTaskState:
    __slots__ = (
        'task_id',
        'error',
        'exit_code',
        'error_code',
        'task_errors',
        'task',
        'term_rd',
        'terminal_status',
        'result_show',
        'archived_hint',
        'upstream_hint',
        'fail_error_class',
        'err_log',
        'err_struct',
        'is_401',
        'ft',
        'token_expiry_ctx',
    )
    __annotations__ = build_annotations(__slots__, _FAIL_TASK_ANNOTATIONS)
    __required__ = frozenset({'task_id', 'error', 'exit_code', 'error_code', 'task_errors'})
    def __init__(self, **fields):
        init_slotted(self, fields, type(self).__required__)

def fail_task(task_id, error, exit_code=-1, error_code: str = "", task_errors=None):
    state = FailTaskState(task_id=task_id, error=error, exit_code=exit_code,
                          error_code=error_code, task_errors=task_errors)
    for _stage in FAIL_TASK_STAGE_FUNCS:
        _stage_result = _stage(state)
        if _stage_result is _STAGE_STOP:
            return None


def start_report_ingestion_loop(loop=None):
    try:
        import asyncio
        _loop = loop or asyncio.get_running_loop()
        _task = _loop.create_task(_ingestion_loop())
        return _task
    except Exception as e:
        log.warning(f"report ingestion loop not started (sync fallback): {e}")
        return None


_REPORT_FAILURE_COUNTS: dict = {}


def _record_report_failure(task_id: str, kind: str, reason: str):
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
            row = c.fetchone()
            if not row:
                return
            _existing = []
            if row[0]:
                try:
                    _existing = json.loads(row[0]) or []
                except Exception:
                    _existing = [row[0]]
            _n = _REPORT_FAILURE_COUNTS.get(f"{task_id}:{kind}", 0) + 1
            _REPORT_FAILURE_COUNTS[f"{task_id}:{kind}"] = _n
            _entry = {
                "error_code": "REPORT_INGESTION_FAILED",
                "kind": kind,
                "task_id": task_id,
                "reason": str(reason)[:300],
                "retries": _n,
                "ts": datetime.now(timezone.utc).isoformat(),
            }
            _existing = [e for e in _existing
                         if not (isinstance(e, dict) and e.get("error_code") == "REPORT_INGESTION_FAILED"
                                 and e.get("kind") == kind)]
            _existing = _existing + [_entry]
            _existing = _existing[-5:]
            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                      (json.dumps(_existing, ensure_ascii=False), task_id))
            _rt_db.commit()
            log.warning(f"report ingestion failed (recorded): task={task_id} kind={kind} "
                        f"retries={_n} reason={reason}")
    except Exception as _e:
        log.warning(f"_record_report_failure failed for {task_id}: {_e}")


async def _ingestion_loop():
    import asyncio
    _report_queue: asyncio.Queue = asyncio.Queue(maxsize=2000)
    global _ASYNC_REPORT_QUEUE
    _ASYNC_REPORT_QUEUE = _report_queue
    while True:
        try:
            batch = [await _report_queue.get()]
            while len(batch) < 50:
                try:
                    batch.append(await asyncio.wait_for(_report_queue.get(), timeout=0.2))
                except asyncio.TimeoutError:
                    break
            with db_lock:
                for kind, tid, payload, seq_start in batch:
                    try:
                        if kind == "messages":
                            report_messages(tid, payload, seq_start=seq_start)
                        elif kind == "progress":
                            report_progress(tid, payload)
                    except Exception as e:
                        log.warning(f"ingestion apply failed: {e}")
                        _record_report_failure(tid, kind, str(e))
                _rt_db.commit()
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.warning(f"ingestion loop error: {e}")
            await asyncio.sleep(1)


_ASYNC_REPORT_QUEUE = None


def enqueue_async_report(kind: str, task_id: str, payload, seq_start: int | None = None,
                         task: dict | None = None) -> dict | None:
    q = _ASYNC_REPORT_QUEUE
    if q is None:
        if kind == "messages":
            return report_messages(task_id, payload, seq_start=seq_start, task=task)
        elif kind == "progress":
            report_progress(task_id, payload)
            return None
        return None
    try:
        q.put_nowait((kind, task_id, payload, seq_start))
        return None
    except Exception:
        if kind == "messages":
            return report_messages(task_id, payload, seq_start=seq_start, task=task)
        elif kind == "progress":
            report_progress(task_id, payload)
        return None


async def wait_task_terminal(task_id: str, timeout: float = 1800.0, poll_interval: float = 1.0) -> dict:
    import asyncio, time as _time
    deadline = _time.monotonic() + timeout
    while True:
        t = get_task(task_id)
        if t and t.get("status") in TASK_TERMINAL_STATUSES:
            return t
        if _time.monotonic() > deadline:
            raise TimeoutError(f"task {task_id} not finished within {timeout}s")
        await asyncio.sleep(poll_interval)


def batch_recover_stale_tasks(timeout_seconds: int = 300) -> dict:
    from datetime import datetime, timezone, timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=timeout_seconds)).isoformat()
    recovered = []
    with db_lock:
        c = _rt_db.cursor()
        try:
            c.execute(
                "SELECT id, runtime_id, event_seq FROM agent_tasks "
                "WHERE status='dispatched' AND started_at IS NOT NULL AND started_at < ? "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM task_messages WHERE task_messages.task_id = agent_tasks.id"
                ") ORDER BY started_at ASC LIMIT 100",
                (cutoff,)
            )
            stale = c.fetchall()
            for row in stale:
                task_id, rid, seq = row[0], row[1], row[2]
                _qbs_sql, _qbs_param = _queued_baseline_set_fragment()
                c.execute(
                    "UPDATE agent_tasks SET status='queued', started_at=NULL"
                    + _qbs_sql + " WHERE id=? AND status='dispatched'",
                    _qbs_param + (task_id,)
                )
                if c.rowcount > 0:
                    if rid:
                        release_busy_slot(rid, cursor=c)
                    recovered.append({"task_id": task_id, "runtime_id": rid, "seq": seq})
            _rt_db.commit()
        except Exception as e:
            log.warning(f"batch_recover_stale_tasks failed: {e}")
            _rt_db.rollback()

    if recovered:
        log.info(f"Batch stale recovery: {len(recovered)} tasks requeued")
    return {"recovered": len(recovered), "tasks": recovered}


def heartbeat_consolidated(credential_id: int, runtime_ids: list[int], client_ip: str = "") -> dict:
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = _rt_db.cursor()
        c.execute(
            "UPDATE runtime_credentials SET last_seen_at=?, last_ip=? WHERE id=? AND status='active'",
            (now, client_ip, credential_id)
        )
        from src.domains.runtime.public import restore_device_state_by_id_cursor
        restore_device_state_by_id_cursor(c, credential_id, now)
        if runtime_ids:
            ph = ",".join("?" for _ in runtime_ids)
            c.execute(
                f"UPDATE agent_runtimes SET status='online', last_seen_at=? WHERE id IN ({ph}) AND credential_id=?",
                [now] + runtime_ids + [credential_id]
            )
        _rt_db.commit()

    return {"status": "ok", "timestamp": now}


def reap_stale_runtimes() -> dict:
    from src.domains.runtime.engine.health import parse_dt
    now = time.time()
    cutoff_iso = (datetime.now(timezone.utc) - timedelta(seconds=_RUNTIME_STALE_SECONDS)).isoformat()
    _recover_cutoff_iso = (datetime.now(timezone.utc) - timedelta(seconds=_get_recover_stale_cfg())).isoformat()
    reaped = []
    with db_lock:
        c = _rt_db.cursor()
        try:
            c.execute(
                "SELECT id, name, credential_id, last_seen_at FROM agent_runtimes "
                "WHERE status IN ('online','upgrading') AND credential_id > 0 "
                "AND (last_seen_at IS NULL OR last_seen_at='' OR last_seen_at < ?)",
                (cutoff_iso,)
            )
            stale = c.fetchall()
            for row in stale:
                rid, rname, cid = row[0], row[1], row[2]
                c.execute(
                    "UPDATE agent_runtimes SET status='offline' WHERE id=?",
                    (rid,)
                )
                _qbs_sql, _qbs_param = _queued_baseline_set_fragment()
                c.execute(
                    "UPDATE agent_tasks SET status='queued', started_at=NULL, runtime_id=0, attempts=attempts+1"
                    + _qbs_sql + " WHERE runtime_id=? AND status='dispatched'",
                    _qbs_param + (rid,)
                )
                recovered = c.rowcount
                try:
                    from src.domains.runtime.engine.task_timeout import (AGENT_TIMEOUT_DEFAULTS,
                                                          DEFAULT_TASK_TIMEOUT, load_timeout_config)
                    _cfg_ad = load_timeout_config().get("agent_defaults") or {}
                    _min_to = min([DEFAULT_TASK_TIMEOUT,
                                   _WORKER_TASK_TIMEOUT_DEFAULT] +
                                  [float(v) for v in AGENT_TIMEOUT_DEFAULTS.values()] +
                                  [float(v) for v in _cfg_ad.values()
                                   if isinstance(v, (int, float)) and float(v) > 0])
                except Exception:
                    _min_to = float(_TASK_RECOVER_STALE_SECONDS)
                _wide_cutoff = (datetime.now(timezone.utc) - timedelta(
                    seconds=min(_min_to, _TASK_RECOVER_STALE_SECONDS))).isoformat()
                c.execute(
                    "SELECT id, agent_type, started_at, env_extra FROM agent_tasks"
                    " WHERE runtime_id=? AND status='running'"
                    "   AND (started_at IS NULL OR started_at='' OR started_at < ?)",
                    (rid, _wide_cutoff)
                )
                for _task_id, _agent_t, _started_at, _task_env_raw in c.fetchall():
                    _task_env = _parse_reap_task_env(_task_env_raw, _task_id)
                    _cut = _recover_cutoff_for_agent(_agent_t or "", _task_env)
                    if _started_at and _cut and _started_at >= _cut:
                        continue
                    try:
                        if task_recently_active(_task_id):
                            log.info(f"reap_stale_runtimes: skip requeue task {_task_id} "
                                     f"(recent task_messages activity, runtime offline)")
                            continue
                    except Exception as _ae:
                        log.warning(f"reap_stale_runtimes: activity guard failed for "
                                    f"task {_task_id}: {_ae}")
                    _qbs_sql2, _qbs_param2 = _queued_baseline_set_fragment()
                    c.execute(
                        "UPDATE agent_tasks SET status='queued', started_at=NULL, runtime_id=0,"
                        " attempts=attempts+1"
                        + _qbs_sql2 + " WHERE id=? AND status='running'",
                        _qbs_param2 + (_task_id,)
                    )
                    recovered += c.rowcount
                if recovered > 0:
                    c.execute(
                        "UPDATE agent_runtimes SET busy_slots=0 WHERE id=?",
                        (rid,)
                    )
                reaped.append({"runtime_id": rid, "name": rname, "recovered_tasks": recovered})
            if stale:
                _rt_db.commit()
        except Exception as e:
            log.warning(f"reap_stale_runtimes failed: {e}")
            try:
                _rt_db.rollback()
            except Exception as _swallow_e:
                log.warning(f"reap_stale_runtimes: swallowed exception: {_swallow_e}")
                _record_swallowed("service.reap_stale_runtimes")

    try:
        _check_stale_queued_tasks()
    except Exception as _sqe:
        log.warning(f"reap_stale_runtimes: _check_stale_queued_tasks failed: {_sqe}")

    try:
        _rel = _release_capacity_pinned_tasks()
        if _rel.get("released"):
            log.info(f"reap_stale_runtimes: released {_rel['released']} capacity-pinned "
                     f"task(s) to pool (scanned={_rel.get('scanned')})")
    except Exception as _rce:
        log.warning(f"reap_stale_runtimes: _release_capacity_pinned_tasks failed: {_rce}")

    try:
        from src.domains.runtime.engine.sandbox_capacity import reconcile_cloud_max_concurrent
        reconcile_cloud_max_concurrent()
    except Exception as _ce:
        log.warning(f"reap_stale_runtimes: cloud max_concurrent reconcile failed: {_ce}")

    try:
        from src.domains.runtime.engine.binding_health import sweep_scene_binding_health
        _bh = sweep_scene_binding_health()
        if not _bh.get("skipped") and (_bh.get("unbound") or _bh.get("error")):
            log.info(f"reap_stale_runtimes: binding health sweep {_bh}")
    except Exception as _bh_e:
        log.warning(f"reap_stale_runtimes: binding health sweep failed: {_bh_e}")

    try:
        from src.domains.runtime.engine.engine_select import _detach_dead_engine_bindings
        _detach_dead_engine_bindings()
    except Exception as _de:
        log.warning(f"reap_stale_runtimes: _detach_dead_engine_bindings failed: {_de}")

    return {"reaped": reaped}


_STALE_QUEUED_THRESHOLD = int(os.environ.get("HEALTH_STALE_QUEUED_THRESHOLD", "120"))
_STALE_QUEUED_HARD_THRESHOLD = int(
    os.environ.get("HEALTH_STALE_QUEUED_HARD_THRESHOLD", "900"))

_STALE_SWEEP_MAX_TASKS = int(
    os.environ.get("GRAPE_STALE_SWEEP_MAX_TASKS", "8") or 8)

_UNCLAIMED_GRACE_MARKER = "unclaimed_grace_at="
_UNCLAIMED_GRACE_SECONDS = int(
    os.environ.get("HEALTH_STALE_QUEUED_GRACE_SECONDS", "120"))
_UNCLAIMED_GRACE_ENABLED = (
    os.environ.get("HEALTH_STALE_QUEUED_GRACE_ENABLED", "1").strip().lower()
    not in ("0", "false", "off", "no"))

_SERVER_CLAIM_COMPENSATION_ENABLED = (
    os.environ.get("GRAPE_SERVER_CLAIM_COMPENSATION", "1").strip().lower()
    not in ("0", "false", "off", "no"))

_UNCLAIMED_GRACE_EXHAUSTED_NOTE = (
    "[unclaimed_grace] exhausted 已复查同会话占槽与 claimer 可认领性并延长一次宽限，"
    "宽限用尽仍未被认领（Issue #5360）")


# ===== 广播池 unclaimed 宽限用尽 → 服务端挑单 + 回队退避 =====
# 广播池（runtime_id=0）内引擎空闲但无 claimer 认领时，宽限用尽由本补偿接管：
# 先回队退避（刷新 900s 计时基线并停放若干秒，等待 claimer 轮询），达到挑单阈值后
# 由调度侧把任务定向给一台有空闲槽且 tag/scope/后端可达的池引擎；服务端无向远端
# 引擎推送 claim 的通道，定向后引擎经 claim(runtime_id) 轮询领取（本地 claimer 同时
# 被立即唤醒）。被选引擎未领取时任务在下个宽限周期回到广播池并轮换候选。回队计数
# 驱动指数退避与挑单轮换，达到上限后维持封顶退避与告警，不把空闲无 claimer 判为
# 终态 failed。定向池（runtime_id>0 且无服务端挑单标记 / source=directed）维持宽限
# 与判死口径。
_UNCLAIMED_REQUEUE_MARKER = "unclaimed_requeue="
_UNCLAIMED_SERVER_PICK_MARKER = "unclaimed_server_pick="
_UNCLAIMED_REQUEUE_ENABLED = (
    os.environ.get("HEALTH_STALE_QUEUED_UNCLAIMED_REQUEUE_ENABLED", "1").strip().lower()
    not in ("0", "false", "off", "no"))


def _unclaimed_env_int(name: str, default: int | None = None) -> int | None:
    """Env-driven int; default used when env 未设。"""
    _raw = os.environ.get(name)
    if not _raw:
        return default
    try:
        _value = int(_raw)
    except (TypeError, ValueError):
        return default
    return _value if _value > 0 else default


# ── 五源 ──────────────────────────────────────────────
# 来源1 (POSIX/标准文档): 无直接 POSIX 对应；广播池退避参数属应用层调度策略
# 来源2 (行为验证): tests/runtime/test_issue_7625_unclaimed_broadcast_requeue.py 验证回队次数/挑单阈值/退避基数/退避封顶的行为
# 来源3 (env 覆盖可调): HEALTH_STALE_QUEUED_UNCLAIMED_*，未设→默认 3/2/30/300
# 来源4 (业务上下文): 广播池无人认领时回队与指数退避，300s 封顶避免长时饥饿
# 来源5 (类比标准库): tenacity RetryWaitExponential 默认 multiplier=1→类似 30s 基数；cap 对齐 5min 超时惯例
# 已定案 docs/issue-7639/pending-values.md — 有值默认 3/2/30/300 + env 覆盖
_UNCLAIMED_REQUEUE_MAX = _unclaimed_env_int(
    "HEALTH_STALE_QUEUED_UNCLAIMED_REQUEUE_MAX", 3)
_UNCLAIMED_SERVER_PICK_AFTER = _unclaimed_env_int(
    "HEALTH_STALE_QUEUED_UNCLAIMED_SERVER_PICK_AFTER", 2)
_UNCLAIMED_REQUEUE_BACKOFF_SECONDS = _unclaimed_env_int(
    "HEALTH_STALE_QUEUED_UNCLAIMED_REQUEUE_BACKOFF_SECONDS", 30)
_UNCLAIMED_REQUEUE_BACKOFF_CAP_SECONDS = _unclaimed_env_int(
    "HEALTH_STALE_QUEUED_UNCLAIMED_REQUEUE_BACKOFF_CAP_SECONDS", 300)

# ===== all_busy 硬窗口判死前的容量宽限 =====
# all_busy（可用引擎全部满载）判死前区分「满载但即将释放」与「容量真不足」：
# 近 N 秒内池内引擎有终态任务释放 → 授予一次宽限继续等待认领；否则维持判死，
# 并在真容量不足时输出 WARNING 容量告警/扩池建议。容量事实源仍为 _real_active_count，
# 释放速率取既有 agent_tasks.completed_at（无需新增表）。宽限只授予一次（marker
# 写后校验 fail-closed），与 unclaimed marker 互不覆盖。
_ALL_BUSY_GRACE_MARKER = "all_busy_grace_at="
_ALL_BUSY_GRACE_SECONDS = int(
    os.environ.get("HEALTH_STALE_QUEUED_ALL_BUSY_GRACE_SECONDS", "120"))
_ALL_BUSY_GRACE_ENABLED = (
    os.environ.get("HEALTH_STALE_QUEUED_ALL_BUSY_GRACE_ENABLED", "1").strip().lower()
    not in ("0", "false", "off", "no"))
_ALL_BUSY_RELEASE_WINDOW_SECONDS = int(
    os.environ.get("HEALTH_STALE_QUEUED_ALL_BUSY_RELEASE_WINDOW_SECONDS", "30"))
_ALL_BUSY_RELEASE_MIN_COUNT = int(
    os.environ.get("HEALTH_STALE_QUEUED_ALL_BUSY_RELEASE_MIN_COUNT", "1"))

_ALL_BUSY_GRACE_EXHAUSTED_NOTE = (
    "已为满载但近窗口有释放的池延长一次容量宽限，宽限用尽仍满载（Issue #5470）")
_ALL_BUSY_CAPACITY_SHORTAGE_NOTE = (
    "近窗口内池内无可释放终态任务，判定容量真不足，建议扩池（提高 max_concurrent 或新增引擎）"
    "（Issue #5470）")


def _read_task_errors(c, task_id: str):
    try:
        _row = c.execute("SELECT errors FROM agent_tasks WHERE id=? AND status='queued'",
                         (task_id,)).fetchone()
        return None if not _row else (_row[0] or "")
    except Exception as _e:
        log.warning(f"_check_stale_queued_tasks: grace read errors failed for {task_id}: {_e}")
        return None


def _unclaimed_grace_granted_epoch(errors_text: str):
    _m = re.search(_UNCLAIMED_GRACE_MARKER + r"([0-9T:.\-+Z]+)", errors_text or "")
    if not _m:
        return None
    try:
        from src.domains.runtime.engine.health import parse_dt
        return parse_dt(_m.group(1))
    except Exception:
        return None


def _request_claim_pull() -> bool:
    try:
        from src.domains.runtime.engine.local_claimer import request_claim_now
        request_claim_now()
        return True
    except Exception as _e:
        log.debug(f"_check_stale_queued_tasks: request_claim_now failed: {_e}")
        return False


def _request_bound_claim_for_runtime(runtime_id: int, task_id: str, event_seq: int,
                                     tag: str = "") -> bool:
    try:
        from src.domains.runtime.engine.local_claimer import request_bound_claim_for_runtime
        return bool(request_bound_claim_for_runtime(runtime_id, task_id, event_seq, tag))
    except Exception as _e:
        log.debug(f"_check_stale_queued_tasks: request_bound_claim_for_runtime "
                  f"({runtime_id}, {task_id}) failed: {_e}")
        return False
def _strip_unclaimed_grace_marker(text: str) -> str:
    """清掉上一轮 unclaimed 宽限 marker，使回队后的新排队 episode 可再获一次宽限。"""
    return re.sub(_UNCLAIMED_GRACE_MARKER + r"[0-9T:.\-+Z]+", "", text or "")


def _server_claim_compensation(c, task_id: str, track: str) -> bool:
    if not _SERVER_CLAIM_COMPENSATION_ENABLED:
        return False
    try:
        c.execute(
            "SELECT status, COALESCE(pool_tag,''), COALESCE(pool_engine_ids,''), "
            "COALESCE(pool_selector,''), COALESCE(repo_key,''), COALESCE(user_id,0), "
            "COALESCE(runtime_id,0), COALESCE(pool_engine_source,''), COALESCE(event_seq,0) "
            "FROM agent_tasks WHERE id=?", (task_id,))
        _row = c.fetchone()
    except Exception as _re:
        log.debug(f"_server_claim_compensation: read task {task_id} failed: {_re}")
        return False
    if not _row:
        return False
    (_status, _tag, _peids, _psel, _repo, _uid, _rid,
     _source, _seq) = _row
    if (_status or "") != "queued":
        return True
    if not _seq:
        return False
    _directed = int(_rid or 0) > 0 or (_source or "") == "directed"
    _explicit = (not _directed) and (_source or "") != "auto"
    if track == "selector":
        try:
            _sel = json.loads(_psel) if _psel else None
        except Exception:
            _sel = None
        if not isinstance(_sel, dict) or not (_sel.get("tags") or []):
            return False
        _candidates = _selector_candidate_engine_ids(
            _sel, _tag or "", repo_key=_repo or "", task_user_id=_uid or 0)
    elif track == "id":
        if not (_directed or _explicit):
            return False
        try:
            _candidates = [int(_x) for _x in (json.loads(_peids) if _peids else [])]
        except Exception:
            _candidates = []
        if not _candidates and _directed and int(_rid or 0) > 0:
            _candidates = [int(_rid)]
    else:
        return False
    _targets: list[int] = []
    for _eid in _candidates:
        try:
            _f = _engine_facts(c, _eid, _tag or "", _repo or "", _uid or 0,
                               require_broadcast=False)
        except Exception:
            _f = None
        if not _f or not _f.get("usable"):
            continue
        if not _engine_has_free_slot(c, int(_eid)):
            continue
        _targets.append(int(_eid))
    if not _targets:
        return False
    _delivered: list[int] = []
    for _eid in _targets:
        if _request_bound_claim_for_runtime(_eid, task_id, int(_seq), _tag or ""):
            _delivered.append(int(_eid))
    if _delivered:
        log.warning(f"_check_stale_queued_tasks: task {task_id} unclaimed past hard "
                    f"window -> delivered bound-claim request to engine(s) {_delivered} "
                    f"({track} track, Issue #7400)")
    try:
        c.execute("SELECT status FROM agent_tasks WHERE id=?", (task_id,))
        _st = c.fetchone()
    except Exception:
        _st = None
    return bool(_st and (_st[0] or "") != "queued")


def _unclaimed_requeue_count(errors_text: str) -> int:
    """errors 中已记录的广播池回队次数（marker 以 ``;`` 收尾，避免 1 命中 10）。"""
    _ms = re.findall(_UNCLAIMED_REQUEUE_MARKER + r"([0-9]+);", errors_text or "")
    return int(_ms[-1]) if _ms else 0


def _server_picked_engine_ids(errors_text: str) -> list:
    """errors 中记录过的服务端挑单目标引擎 id（用于轮换候选，避免反复挑同一台）。"""
    return [int(x) for x in re.findall(
        _UNCLAIMED_SERVER_PICK_MARKER + r"([0-9]+);", errors_text or "")]


def _unclaimed_requeue_backoff(count: int) -> int:
    """第 count 次回队的停放秒数（指数退避，封顶 ``_UNCLAIMED_REQUEUE_BACKOFF_CAP_SECONDS``）。"""
    if _UNCLAIMED_REQUEUE_BACKOFF_SECONDS is None or _UNCLAIMED_REQUEUE_BACKOFF_CAP_SECONDS is None:
        return 0
    _base = max(1, _UNCLAIMED_REQUEUE_BACKOFF_SECONDS)
    _secs = _base * (2 ** max(0, count - 1))
    return min(max(1, _UNCLAIMED_REQUEUE_BACKOFF_CAP_SECONDS), _secs)


def _idle_unclaimed_broadcast_engine_ids(c, engine_ids: list, pool_tag: str = "",
                                         repo_key: str = "", task_user_id=0,
                                         *, require_broadcast: bool = True,
                                         facts_cache: dict | None = None) -> list:
    """池内「空闲槽 + tag/scope/后端可达」的广播候选引擎 id。

    与 ``_classify_unclaimed_reason`` 同一把尺子；这些就是「引擎空闲却未被认领」的
    可见性诊断对象——服务端挑单从其中定向一台，回队诊断据此说明有多少台无人认领。
    ``facts_cache`` 供调用方复用已采集的逐引擎事实，避免二次采集。Lock contract：调用方已持有 db_lock。
    """
    _out = []
    for _eid in engine_ids or []:
        _facts = None
        if facts_cache is not None:
            try:
                _facts = facts_cache.get(int(_eid))
            except (TypeError, ValueError):
                _facts = None
        try:
            _bucket = _classify_unclaimed_engine_reason(
                c, _eid, pool_tag, repo_key, task_user_id,
                require_broadcast=require_broadcast, facts=_facts)
        except Exception:  # noqa: BLE001 - 单引擎取事实失败不阻断整体
            continue
        if _bucket == "unclaimed":
            _out.append(int(_eid))
    return _out


def _write_broadcast_unclaimed_transition(c, task_id: str, old_errors: str,
                                          new_errors: str, *, parked_until,
                                          extra_sets=(), extra_params=(),
                                          event_result: str = "") -> bool:
    """广播池 unclaimed 状态转换的共用写库骨架（回队退避 / 服务端挑单）。

    UPDATE 以旧 errors 文本做精确 CAS：多主控并发时只有一方能把同一状态写成功，
    失败方不会把已挑单任务写回队/停放，也不会重复累加回队计数。停放列与计时基线
    按 schema 可用性写入。Lock contract：调用方已持有 db_lock。
    """
    try:
        _cols = _table_columns("agent_tasks") or set()
    except Exception:  # noqa: BLE001
        _cols = set()
    _sets = ["errors=?"]
    _params = [new_errors]
    _sets.extend(extra_sets)
    _params.extend(extra_params)
    if "queue_parked_until" in _cols:
        _sets.append("queue_parked_until=?")
        _params.append(parked_until)
    try:
        from src.domains.runtime.engine.queued_baseline import (
            queued_baseline_set_fragment as _qset)
        _qsql, _qparam = _qset()
    except Exception:  # noqa: BLE001
        _qsql, _qparam = "", ()
    try:
        c.execute(
            f"UPDATE agent_tasks SET {', '.join(_sets)}{_qsql} "
            "WHERE id=? AND status='queued' AND COALESCE(errors,'')=?",
            tuple(_params) + tuple(_qparam) + (task_id, old_errors or ""))
        if c.rowcount <= 0:
            return False
        if event_result:
            try:
                _row_ev = c.execute(
                    "SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
                _evt = _row_ev[0] if _row_ev else 0
                if _evt:
                    c.execute(
                        "UPDATE events SET status='pending', result=? "
                        "WHERE seq=? AND status IN ('running','pending','dispatched','queued')",
                        (event_result, _evt))
            except Exception as _ee:
                log.warning(f"_check_stale_queued_tasks: unclaimed event sync failed "
                            f"for {task_id}: {_ee}")
        _rt_db.commit()
    except Exception as _e:
        log.warning(f"_check_stale_queued_tasks: unclaimed transition failed for {task_id}: {_e}")
        try:
            _rt_db.rollback()
        except Exception:
            pass
        return False
    return True


def _write_broadcast_unclaimed_requeue(c, task_id: str, track: str, errors_text: str,
                                       count: int, idle_ids: list, backoff: int) -> bool:
    """广播池 unclaimed 宽限用尽 → 回队 + 退避（保持 queued，刷新计时基线）。

    回队同时把 ``runtime_id`` 归零：服务端挑单后未被领取的任务由此回到广播池，
    避免落入定向池判死路径。Lock contract：调用方已持有 db_lock。
    """
    _until = (datetime.now(timezone.utc) + timedelta(seconds=backoff)).isoformat()
    _diag = (f"[unclaimed_grace] {track} 轨广播池宽限用尽，第 {count}/{_UNCLAIMED_REQUEUE_MAX} "
             f"次回队退避 {backoff}s；池内 {len(idle_ids)} 台空闲引擎未认领"
             f"（下次宽限用尽后由服务端挑单接管，Issue #7625） "
             f"{_UNCLAIMED_REQUEUE_MARKER}{count};")
    from src.domains.runtime.engine.queue_starve import append_diag
    _new = append_diag(_strip_unclaimed_grace_marker(errors_text), _diag)
    _ok = _write_broadcast_unclaimed_transition(
        c, task_id, errors_text, _new, parked_until=_until,
        extra_sets=["runtime_id=0"],
        event_result=(f"广播池无人认领，已回队退避 {backoff}s 等待 claimer 轮询"
                      f"（第 {count}/{_UNCLAIMED_REQUEUE_MAX} 次，Issue #7625）"))
    if not _ok:
        return False
    _request_claim_pull()
    log.warning(f"[unclaimed_grace] task {task_id} broadcast unclaimed -> requeue "
                f"{count}/{_UNCLAIMED_REQUEUE_MAX} parked {backoff}s until {_until}, "
                f"idle_engines={len(idle_ids)} (Issue #7625)")
    return True


def _server_pick_broadcast_engine(c, task_id: str, track: str, errors_text: str,
                                  count: int, idle_ids: list) -> bool:
    """服务端主动挑单：把广播池任务定向给一台空闲且 tag/scope 匹配的池引擎。

    只改路由（``runtime_id`` 设为候选引擎），不代引擎 claim——引擎自身下一轮
    ``claim(runtime_id)`` 即可领取；本地 claimer 由 ``_request_claim_pull`` 立即唤醒，
    远端引擎经其 claim 轮询（长轮询 ≤60s）领取。候选优先排除 errors 中已挑过的引擎，
    全部挑过后再轮换；被选引擎未领取时任务在下个宽限周期回广播池重新挑单。
    Lock contract：调用方已持有 db_lock。
    """
    if not idle_ids:
        return False
    _used = set(_server_picked_engine_ids(errors_text))
    _candidates = [eid for eid in idle_ids if eid not in _used] or idle_ids
    _chosen = _candidates[0]
    _diag = (f"[unclaimed_grace] {track} 轨广播池连续 {count} 次无人认领，服务端挑单定向 "
             f"engine {_chosen}（{len(idle_ids)} 台空闲候选）交其 claim 领取（Issue #7625） "
             f"{_UNCLAIMED_SERVER_PICK_MARKER}{_chosen};")
    from src.domains.runtime.engine.queue_starve import append_diag
    _new = append_diag(_strip_unclaimed_grace_marker(errors_text), _diag)
    _new = append_diag(_new, f"{_UNCLAIMED_REQUEUE_MARKER}{count};")
    _ok = _write_broadcast_unclaimed_transition(
        c, task_id, errors_text, _new, parked_until=None,
        extra_sets=["runtime_id=?"], extra_params=[_chosen])
    if not _ok:
        return False
    _request_claim_pull()
    log.warning(f"[unclaimed_grace] task {task_id} broadcast unclaimed -> server pick "
                f"engine {_chosen} (idle candidates={len(idle_ids)}, Issue #7625)")
    return True


def _alert_pool_idle_no_claimer(pool_tag: str, repo_key: str, engine_count: int,
                                idle_count: int, attempt: int, track: str) -> None:
    """池内引擎空闲但无 claimer 认领的节流告警（观测项，不阻断恢复链路）。"""
    try:
        from src.domains.runtime.engine.binding_health import alert_pool_idle_no_claimer
        alert_pool_idle_no_claimer(pool_tag or "", repo_key or "", engine_count,
                                   idle_count, attempt, track or "id")
    except Exception as _ae:  # noqa: BLE001 - 告警异常不得阻断任务恢复
        log.warning(f"[unclaimed_grace] pool_idle_no_claimer alert failed for "
                    f"task track={track} pool_tag={pool_tag or '-'}: {_ae}")


def _broadcast_unclaimed_recover(c, task_id: str, track: str, engine_ids: list,
                                 pool_tag: str = "", repo_key: str = "", task_user_id=0,
                                 *, require_broadcast: bool = True,
                                 facts_cache: dict | None = None) -> bool:
    """广播池 unclaimed 宽限用尽时接管：服务端挑单 / 回队退避。

    仅在 ``unclaimed`` 桶调用（池内确有空闲且 tag/scope/后端可达的引擎）。返回 True =
    已回队或已定向（任务保持 queued，调用方不得判死）；False = 写入失败且无并发方
    接管，交回既有判死口径。回队计数封顶后维持封顶退避与告警，不终态判死。
    Lock contract：调用方已持有 db_lock。
    """
    if (not _UNCLAIMED_REQUEUE_ENABLED
            or _UNCLAIMED_REQUEUE_MAX is None
            or _UNCLAIMED_REQUEUE_BACKOFF_SECONDS is None
            or _UNCLAIMED_REQUEUE_BACKOFF_CAP_SECONDS is None):
        return False
    _errors = _read_task_errors(c, task_id)
    if _errors is None:
        return False
    _count = _unclaimed_requeue_count(_errors)
    _next = min(_count + 1, _UNCLAIMED_REQUEUE_MAX)
    _idle = _idle_unclaimed_broadcast_engine_ids(
        c, engine_ids, pool_tag, repo_key, task_user_id,
        require_broadcast=require_broadcast, facts_cache=facts_cache)
    _handled = False
    if _UNCLAIMED_SERVER_PICK_AFTER is not None and _next >= _UNCLAIMED_SERVER_PICK_AFTER and _idle:
        _handled = _server_pick_broadcast_engine(
            c, task_id, track, _errors, _next, _idle)
    if not _handled:
        _handled = _write_broadcast_unclaimed_requeue(
            c, task_id, track, _errors, _next, _idle, _unclaimed_requeue_backoff(_next))
    if not _handled:
        _now_errors = _read_task_errors(c, task_id)
        return _now_errors is not None and _now_errors != _errors
    if _idle:
        _alert_pool_idle_no_claimer(
            pool_tag, repo_key, len(engine_ids or []), len(_idle), _next, track)
    return True


def _grant_unclaimed_grace(c, task_id: str, track: str, errors_text: str) -> bool:
    _now = datetime.now(timezone.utc).isoformat()
    _note = (f"{_UNCLAIMED_GRACE_MARKER}{_now} [unclaimed_grace] {track} 轨在 "
             f"{_STALE_QUEUED_HARD_THRESHOLD}s 硬窗口命中 unclaimed；已复查同会话占槽与 "
             f"claimer 可认领性（存在空闲引擎），延长 {_UNCLAIMED_GRACE_SECONDS}s 宽限并"
             f"主动触发 claim 拉取（Issue #5360）")
    try:
        from src.domains.runtime.engine.queue_starve import append_diag
        _new = append_diag(errors_text, _note)
        if _UNCLAIMED_GRACE_MARKER not in (_new or ""):
            log.warning(f"_check_stale_queued_tasks: grace marker not persisted for {task_id} "
                        f"-> refuse grant (fail-closed)")
            return False
        c.execute("UPDATE agent_tasks SET errors=? WHERE id=? AND status='queued'",
                  (_new, task_id))
        if c.rowcount <= 0:
            return False
        _rt_db.commit()
    except Exception as _e:
        log.warning(f"_check_stale_queued_tasks: grant unclaimed grace failed for {task_id}: {_e}")
        return False
    _request_claim_pull()
    log.warning(f"_check_stale_queued_tasks: task {task_id} hard-window unclaimed -> "
                f"granted one {_UNCLAIMED_GRACE_SECONDS}s grace + triggered claim pull "
                f"(Issue #5360)")
    return True


def _unclaimed_grace_decision(c, task_id: str, track: str) -> str:
    if not _UNCLAIMED_GRACE_ENABLED:
        return "disabled"
    _errors = _read_task_errors(c, task_id)
    if _errors is None:
        return "disabled"
    if _UNCLAIMED_GRACE_MARKER not in (_errors or ""):
        _ok = _stale_queued_write(
            task_id, lambda _wc: _grant_unclaimed_grace(_wc, task_id, track, _errors))
        return "granted" if _ok else "disabled"
    _granted = _unclaimed_grace_granted_epoch(_errors)
    if _granted is None:
        return "exhausted"
    if time.time() < _granted + _UNCLAIMED_GRACE_SECONDS:
        _request_claim_pull()
        return "waiting"
    return "exhausted"


def _recent_release_count(c, engine_ids: list, window_seconds: int):
    if not engine_ids or window_seconds <= 0:
        return 0
    _ids = []
    for _eid in engine_ids:
        try:
            _ids.append(int(_eid))
        except (TypeError, ValueError):
            continue
    if not _ids:
        return 0
    _cutoff = (datetime.now(timezone.utc) - timedelta(seconds=window_seconds)).isoformat()
    _ph = ",".join("?" for _ in _ids)
    _st_ph = ",".join("?" for _ in TASK_TERMINAL_STATUSES)
    try:
        c.execute(
            "SELECT COUNT(*) FROM agent_tasks WHERE runtime_id IN (" + _ph + ") "
            "AND status IN (" + _st_ph + ") AND completed_at >= ?",
            tuple(_ids) + tuple(TASK_TERMINAL_STATUSES) + (_cutoff,))
        _r = c.fetchone()
        return int(_r[0]) if _r else 0
    except Exception as _e:
        log.warning(f"_recent_release_count failed for engines {_ids}: {_e}")
        return None


def _all_busy_grace_granted_epoch(errors_text: str):
    _ms = re.findall(_ALL_BUSY_GRACE_MARKER + r"([0-9T:.\-+Z]+)", errors_text or "")
    if not _ms:
        return None
    try:
        from src.domains.runtime.engine.health import parse_dt
        return parse_dt(_ms[-1])
    except Exception:
        return None


def _strip_all_busy_grace_markers(text: str) -> str:
    return re.sub(_ALL_BUSY_GRACE_MARKER + r"[0-9T:.\-+Z]+", "", text or "")


def _task_queued_episode_epoch(c, task_id: str):
    try:
        from src.domains.runtime.engine.health import parse_dt
        _col = "serial_wait_since" if _has_queued_baseline_column() else "NULL"
        _row = c.execute(
            f"SELECT created_at, {_col} FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    except Exception:
        return None
    if not _row:
        return None
    _epochs = []
    for _v in (_row[0], _row[1]):
        if not _v:
            continue
        try:
            _e = parse_dt(_v)
        except Exception:
            _e = None
        if _e is not None:
            _epochs.append(_e)
    return max(_epochs) if _epochs else None


def _all_busy_grace_marker_is_current(c, task_id: str, granted_epoch) -> bool:
    if granted_epoch is None:
        return False
    _base = _task_queued_episode_epoch(c, task_id)
    if _base is None:
        return True
    return granted_epoch >= _base


def _grant_all_busy_grace(c, task_id: str, track: str, errors_text: str,
                          recent_release: int) -> bool:
    _now = datetime.now(timezone.utc).isoformat()
    _note = (f"{_ALL_BUSY_GRACE_MARKER}{_now} [all_busy_grace] {track} 轨在 "
             f"{_STALE_QUEUED_HARD_THRESHOLD}s 硬窗口命中 all_busy；近 "
             f"{_ALL_BUSY_RELEASE_WINDOW_SECONDS}s 内池内释放 {recent_release} 个终态任务，"
             f"判定为满载但即将释放，延长 {_ALL_BUSY_GRACE_SECONDS}s 容量宽限（Issue #5470）")
    try:
        from src.domains.runtime.engine.queue_starve import append_diag
        _new = append_diag(_strip_all_busy_grace_markers(errors_text), _note)
        if _ALL_BUSY_GRACE_MARKER not in (_new or ""):
            log.warning(f"_check_stale_queued_tasks: all_busy grace marker not persisted for "
                        f"{task_id} -> refuse grant (fail-closed)")
            return False
        c.execute(
            "UPDATE agent_tasks SET errors=? WHERE id=? AND status='queued' "
            "AND (errors IS NULL OR instr(errors, ?) = 0)",
            (_new, task_id, _ALL_BUSY_GRACE_MARKER))
        if c.rowcount <= 0:
            return False
        _rt_db.commit()
    except Exception as _e:
        log.warning(f"_check_stale_queued_tasks: grant all_busy grace failed for {task_id}: {_e}")
        return False
    _request_claim_pull()
    log.warning(f"_check_stale_queued_tasks: task {task_id} hard-window all_busy -> "
                f"granted one {_ALL_BUSY_GRACE_SECONDS}s capacity grace "
                f"(recent_release={recent_release}, Issue #5470)")
    return True


def _all_busy_grace_decision(c, task_id: str, engine_ids: list, track: str) -> tuple:
    if not _ALL_BUSY_GRACE_ENABLED:
        return "disabled", None
    _errors = _read_task_errors(c, task_id)
    if _errors is None:
        return "disabled", None
    _granted = (_all_busy_grace_granted_epoch(_errors)
                if _ALL_BUSY_GRACE_MARKER in (_errors or "") else None)
    if _granted is not None and _all_busy_grace_marker_is_current(c, task_id, _granted):
        if time.time() < _granted + _ALL_BUSY_GRACE_SECONDS:
            _request_claim_pull()
            return "waiting", None
        return "exhausted", None
    if _granted is not None:
        _cleared = _strip_all_busy_grace_markers(_errors)
        if _ALL_BUSY_GRACE_MARKER not in _cleared:
            def _clear_marker(_wc):
                _wc.execute("UPDATE agent_tasks SET errors=? WHERE id=? AND status='queued'",
                            (_cleared, task_id))
                if _wc.rowcount > 0:
                    _rt_db.commit()
                    return True
                return False
            try:
                if _stale_queued_write(task_id, _clear_marker):
                    _errors = _cleared
            except Exception as _ce:
                log.warning(f"_check_stale_queued_tasks: clear stale all_busy marker "
                            f"failed for {task_id}: {_ce}")
    _recent = _recent_release_count(c, engine_ids, _ALL_BUSY_RELEASE_WINDOW_SECONDS)
    if _recent is None:
        return "disabled", None
    if _recent < _ALL_BUSY_RELEASE_MIN_COUNT:
        return "no_capacity", _recent
    if _stale_queued_write(
            task_id,
            lambda _wc: _grant_all_busy_grace(_wc, task_id, track, _errors, _recent)):
        return "granted", _recent
    _now_errors = _read_task_errors(c, task_id)
    if _now_errors is not None:
        _now_granted = _all_busy_grace_granted_epoch(_now_errors)
        if _now_granted is not None and _all_busy_grace_marker_is_current(
                c, task_id, _now_granted):
            return "waiting", _recent
    return "disabled", None


def _evaluate_all_busy_grace(c, task_id: str, engine_ids: list, track: str,
                             pool_tag: str = "") -> tuple:
    try:
        _state, _recent = _all_busy_grace_decision(c, task_id, engine_ids, track)
    except Exception as _e:
        log.warning(f"_check_stale_queued_tasks: {track} all_busy grace decision "
                    f"failed for {task_id}: {_e}")
        return False, ""
    if _state in ("granted", "waiting"):
        return True, ""
    if _state in ("exhausted", "no_capacity"):
        _note = (_ALL_BUSY_GRACE_EXHAUSTED_NOTE if _state == "exhausted"
                 else _ALL_BUSY_CAPACITY_SHORTAGE_NOTE)
        _log_all_busy_capacity_alert(c, task_id, engine_ids, pool_tag, _recent)
        return False, _note
    return False, ""


def _log_all_busy_capacity_alert(c, task_id: str, engine_ids: list, pool_tag: str = "",
                                 recent_release=None):
    _ids = []
    for _eid in engine_ids:
        try:
            _ids.append(int(_eid))
        except (TypeError, ValueError):
            continue
    _details = []
    if _ids:
        _ph = ",".join("?" for _ in _ids)
        try:
            c.execute("SELECT id, name, max_concurrent FROM agent_runtimes WHERE id IN ("
                      + _ph + ")", tuple(_ids))
            _cfg = {int(_r[0]): (_r[1], _r[2]) for _r in c.fetchall()}
        except Exception:
            _cfg = {}
        try:
            _slot_ph = ",".join("?" for _ in _SLOT_OCCUPYING_STATUSES)
            c.execute("SELECT runtime_id, COUNT(*) FROM agent_tasks WHERE runtime_id IN ("
                      + _ph + ") AND status IN (" + _slot_ph + ") "
                      "GROUP BY runtime_id",
                      tuple(_ids) + _SLOT_OCCUPYING_STATUSES)
            _active = {int(_r[0]): int(_r[1] or 0) for _r in c.fetchall()}
        except Exception:
            _active = {}
        for _eid in _ids:
            _name, _max = _cfg.get(_eid, (None, None))
            _n = _active.get(_eid, 0)
            if _max is None:
                _details.append(f"{_name or _eid}(active={_n})")
            else:
                _details.append(f"{_name or _eid}(active={_n}/max={_max})")
    if recent_release is None:
        recent_release = _recent_release_count(c, engine_ids, _ALL_BUSY_RELEASE_WINDOW_SECONDS)
    log.warning(
        f"all_busy capacity exhausted for task {task_id}: pool_tag={pool_tag or '-'} "
        f"engines=[{', '.join(_details)}] recent_release({_ALL_BUSY_RELEASE_WINDOW_SECONDS}s)="
        f"{recent_release}; 建议扩池（提高 max_concurrent 或新增引擎）(Issue #5470)")


def _has_queued_baseline_column() -> bool:
    return "serial_wait_since" in _table_columns("agent_tasks")


from src.domains.runtime.engine.queued_baseline import (
    queued_baseline_set_fragment as _qbs_set_fragment,
    queued_baseline_clear_fragment as _qbs_clear_fragment,
)


def _queued_baseline_set_fragment() -> tuple[str, tuple]:
    return _qbs_set_fragment()


def _queued_baseline_clear_fragment() -> tuple[str, tuple]:
    return _qbs_clear_fragment()


def _mark_waiting_serialized_session(c, tid: str, holder: str):
    _now = datetime.now(timezone.utc).isoformat()
    _mark_text = (f"waiting_serialized_session={holder}（同 issue_session 已有 dispatched/running "
                  f"兄弟占槽，排队合法，兄弟终态后重新计时）")
    _baseline_col = ("serial_wait_since" if _has_queued_baseline_column()
                     else "created_at")
    try:
        c.execute(
            f"UPDATE agent_tasks SET {_baseline_col}=?, "
            "result_text=CASE WHEN COALESCE(result_text,'')='' "
            "OR result_text LIKE 'waiting_serialized_session=%' THEN ? ELSE result_text END "
            "WHERE id=? AND status='queued'",
            (_now, _mark_text, tid))
        _rt_db.commit()
        log.info(f"_check_stale_queued_tasks: task {tid} waiting_serialized_session={holder}, "
                 f"skip judgement and reset hard-window baseline this round (Issue #3635)")
    except Exception as _e:
        log.warning(f"_check_stale_queued_tasks: record waiting_serialized_session "
                    f"for {tid} failed: {_e}")


def _task_pool_engine_source(c, task_id: str) -> str:
    try:
        c.execute("SELECT pool_engine_source FROM agent_tasks WHERE id=?", (task_id,))
        _sr = c.fetchone()
        return (_sr[0] or "") if _sr else ""
    except Exception:
        return ""


def _resolve_stale_broadcast_disabled(c, task_id, engine_ids, task_tag, task_repo, task_uid,
                                      task_source, require_broadcast, broadcast=False,
                                      explicit=False, hard_expired=False) -> bool:
    _bucket = _classify_unclaimed_reason(
        c, engine_ids, task_tag or "",
        repo_key=task_repo or "", task_user_id=task_uid or 0,
        require_broadcast=require_broadcast)
    if _bucket == "tag_map_empty":
        log.warning(f"_check_stale_queued_tasks: engine(s) {engine_ids} have no tag "
                    f"capability for {task_tag or '-'} -> fail task {task_id} (Issue #7400)")
        _stale_queued_write(
            task_id, lambda _wc: _fail_task_pool_unclaimed(
                _wc, task_id, engine_ids, task_tag or "",
                waited_seconds=_STALE_QUEUED_HARD_THRESHOLD,
                repo_key=task_repo or "", task_user_id=task_uid or 0,
                require_broadcast=require_broadcast, broadcast=broadcast,
                explicit=explicit))
        return True
    if _bucket == "all_busy":
        if not hard_expired:
            return True
        _skip, _note = _evaluate_all_busy_grace(
            c, task_id, engine_ids, "id", task_tag or "")
        if _skip:
            return True
        _stale_queued_write(
            task_id, lambda _wc: _fail_task_pool_unclaimed(
                _wc, task_id, engine_ids, task_tag or "",
                waited_seconds=_STALE_QUEUED_HARD_THRESHOLD,
                repo_key=task_repo or "", task_user_id=task_uid or 0,
                require_broadcast=require_broadcast, broadcast=broadcast,
                explicit=explicit, note=_note))
        return True
    if _bucket != "broadcast_disabled":
        return False
    _source = task_source or _task_pool_engine_source(c, task_id)
    log.warning(f"_check_stale_queued_tasks: engine(s) {engine_ids} broadcast disabled, "
                f"source={_source or '-'} -> fail task {task_id} (Issue #5935/#6719/#6990)")
    _stale_queued_write(
        task_id, lambda _wc: _fail_task_pool_unclaimed(
            _wc, task_id, engine_ids, task_tag or "",
            waited_seconds=_STALE_QUEUED_HARD_THRESHOLD,
            repo_key=task_repo or "", task_user_id=task_uid or 0,
            require_broadcast=require_broadcast, broadcast=broadcast, explicit=explicit))
    return True


def _fail_task_binding_unbound(c, task_id: str, state: dict, repo_key: str = "",
                               agent_type: str = ""):
    from datetime import datetime, timezone
    try:
        from src.domains.runtime.engine.binding_health import (
            alert_binding_unbound, fast_fail_seconds, unbound_fast_fail_reason)
    except Exception:
        fast_fail_seconds = lambda: 120
        unbound_fast_fail_reason = lambda s, repo_key="": "[unbound] 绑定实例全部解析不到"
        alert_binding_unbound = None
    scene_id = (state or {}).get("scene_id") or ""
    reason = unbound_fast_fail_reason(state or {}, repo_key=repo_key)
    reason += f"（快速失败窗口 {fast_fail_seconds()}s）"
    _now = datetime.now(timezone.utc).isoformat()
    _fail_task_with_reason(
        c, task_id, reason, _now,
        log_msg=f"task {task_id} failed: scene binding unbound (Issue #5512) "
                f"scene={scene_id} agent={agent_type}")
    if alert_binding_unbound is not None and scene_id:
        try:
            alert_binding_unbound(repo_key, scene_id, agent_type, state or {})
        except Exception as _ae:
            log.warning(f"_fail_task_binding_unbound: alert failed for {task_id}: {_ae}")


def _consecutive_unclaimed_streak(c, scene_id: str, agent_type: str,
                                  limit: int = 20) -> int:
    if not scene_id:
        return 0
    try:
        c.execute(
            "SELECT a.status, a.errors FROM agent_tasks a "
            "JOIN events e ON e.seq = a.event_seq "
            "WHERE e.scene_id=? AND a.agent_type=? "
            "AND a.status IN ('failed','completed') AND a.completed_at IS NOT NULL "
            "ORDER BY a.completed_at DESC LIMIT ?",
            (scene_id, agent_type or "", int(limit)))
        rows = c.fetchall()
    except Exception as e:
        log.warning(f"_consecutive_unclaimed_streak: query failed scene={scene_id}: {e}")
        return 0
    streak = 0
    for status, errors in rows:
        txt = (errors or "")
        if status == "failed" and "unclaimed" in txt.lower():
            streak += 1
        else:
            break
    return streak


def _binding_key(engine_ids) -> str:
    try:
        _ids = sorted({int(x) for x in (engine_ids or []) if int(x) > 0})
    except (TypeError, ValueError):
        return ""
    return json.dumps(_ids) if _ids else ""


def _binding_set(engine_ids) -> frozenset:
    try:
        return frozenset(int(x) for x in (engine_ids or []) if int(x) > 0)
    except (TypeError, ValueError):
        return frozenset()


def _stored_binding_set(stored) -> frozenset:
    if not stored:
        return frozenset()
    try:
        _vals = json.loads(stored) if isinstance(stored, str) else stored
    except (TypeError, ValueError):
        return frozenset()
    return _binding_set(_vals)


def _consecutive_unclaimed_streak_by_binding(c, engine_ids, agent_type: str,
                                             limit: int = 20) -> int:
    target = _binding_set(engine_ids)
    if not target:
        return 0
    _scan = max(int(limit) * 50, 200)
    try:
        c.execute(
            "SELECT status, errors, pool_engine_ids FROM agent_tasks "
            "WHERE agent_type=? "
            "AND status IN ('failed','completed') AND completed_at IS NOT NULL "
            "ORDER BY completed_at DESC LIMIT ?",
            (agent_type or "", _scan))
        rows = c.fetchall()
    except Exception as e:
        log.warning(f"_consecutive_unclaimed_streak_by_binding: query failed: {e}")
        return 0
    streak = 0
    matched = 0
    for status, errors, stored in rows:
        if _stored_binding_set(stored) != target:
            continue
        txt = (errors or "")
        if status == "failed" and "unclaimed" in txt.lower():
            streak += 1
            matched += 1
            if matched >= int(limit):
                break
        else:
            break
    return streak


def _iter_locked_rows(ids, fetch_row):
    for _tid in ids:
        with db_lock:
            _row = fetch_row(_tid)
        if _row is None:
            continue
        yield _row


def _stale_queued_write(tid, fn):
    with db_lock:
        wc = _rt_db.cursor()
        try:
            wc.execute("SELECT status FROM agent_tasks WHERE id=?", (tid,))
            _row = wc.fetchone()
            if not _row or (_row[0] or "") != "queued":
                return None
            return fn(wc)
        finally:
            try:
                wc.close()
            except Exception:
                pass


def _check_stale_queued_tasks():
    _now = datetime.now(timezone.utc)
    cutoff = (_now - timedelta(seconds=_STALE_QUEUED_THRESHOLD)).isoformat()
    _stale_cutoff_epoch = _now.timestamp() - _STALE_QUEUED_THRESHOLD
    try:
        with _stale_sweep_facts_cache():
            with db_lock:
                c = _rt_db.cursor()
                try:
                    _tasks_cols = _table_columns("agent_tasks")
                    _serial_sel = ("serial_wait_since"
                                   if "serial_wait_since" in _tasks_cols else "''")
                    _exp_sel = ("pool_explicit" if "pool_explicit" in _tasks_cols else "0")
                    _source_sel = ("pool_engine_source"
                                   if "pool_engine_source" in _tasks_cols else "''")
                    _evseq_sel = ("event_seq"
                                  if "event_seq" in _tasks_cols else "0")
                    try:
                        from src.domains.runtime.engine.binding_health import (
                            fast_fail_seconds as _ff_seconds_fn)
                        _ff_seconds = max(1, int(_ff_seconds_fn()))
                    except Exception:
                        _ff_seconds = _STALE_QUEUED_THRESHOLD
                    _ff_cutoff_epoch = _now.timestamp() - _ff_seconds
                    _scan_cutoff = (_now - timedelta(
                        seconds=min(_STALE_QUEUED_THRESHOLD, _ff_seconds))).isoformat()
                    c.execute(
                        "SELECT id, pool_engine_ids, pool_tag, repo_key, user_id, created_at, "
                        f"{_serial_sel}, {_exp_sel}, runtime_id, {_source_sel}, {_evseq_sel} FROM agent_tasks "
                        "WHERE status='queued' AND pool_engine_ids!='' AND pool_engine_ids IS NOT NULL "
                        "AND created_at <= ? ORDER BY created_at ASC LIMIT ?",
                        (_scan_cutoff, _STALE_SWEEP_MAX_TASKS))
                    _ids_bound = [_r[0] for _r in c.fetchall()]
                    c.execute(
                        "SELECT id FROM agent_tasks "
                        "WHERE status='queued' AND pool_selector IS NOT NULL AND pool_selector!='' "
                        "AND created_at <= ? ORDER BY created_at ASC LIMIT ?",
                        (cutoff, _STALE_SWEEP_MAX_TASKS))
                    _ids_selector = [_r[0] for _r in c.fetchall()]
                    c.execute(
                        "SELECT id FROM agent_tasks "
                        "WHERE status='queued' AND (pool_engine_ids='' OR pool_engine_ids IS NULL) "
                        "AND (pool_selector IS NULL OR pool_selector='') "
                        "AND event_type='chat' AND created_at <= ? "
                        "ORDER BY created_at ASC LIMIT ?",
                        (cutoff, _STALE_SWEEP_MAX_TASKS))
                    _ids_chat = [_r[0] for _r in c.fetchall()]
                finally:
                    try:
                        c.close()
                    except Exception:
                        pass

            def _fetch_bound_row(_tid):
                _fc = _rt_db.cursor()
                try:
                    _fc.execute(
                        "SELECT id, pool_engine_ids, pool_tag, repo_key, user_id, created_at, "
                        f"{_serial_sel}, {_exp_sel}, runtime_id, {_source_sel}, {_evseq_sel} FROM agent_tasks "
                        "WHERE id=? AND status='queued'", (_tid,))
                    return _fc.fetchone()
                finally:
                    try:
                        _fc.close()
                    except Exception:
                        pass

            def _fetch_selector_row(_tid):
                _fc = _rt_db.cursor()
                try:
                    _fc.execute(
                        "SELECT id, pool_selector, pool_tag, repo_key, user_id, created_at, "
                        f"{_serial_sel}, COALESCE(runtime_id,0) FROM agent_tasks "
                        "WHERE id=? AND status='queued'", (_tid,))
                    return _fc.fetchone()
                finally:
                    try:
                        _fc.close()
                    except Exception:
                        pass

            def _fetch_chat_row(_tid):
                _fc = _rt_db.cursor()
                try:
                    _fc.execute(
                        "SELECT id, runtime_id, user_id FROM agent_tasks "
                        "WHERE id=? AND status='queued'", (_tid,))
                    return _fc.fetchone()
                finally:
                    try:
                        _fc.close()
                    except Exception:
                        pass
            import json as _json
            from src.domains.runtime.engine.health import parse_dt as _parse_dt

            def _hard_baseline_epoch(created_at, serial_wait_since):
                _epochs = []
                for _v in (created_at, serial_wait_since):
                    if not _v:
                        continue
                    try:
                        _e = _parse_dt(_v)
                    except Exception:
                        _e = None
                    if _e is not None:
                        _epochs.append(_e)
                return max(_epochs) if _epochs else None

            _hard_cutoff_epoch = (datetime.now(timezone.utc)
                                  - timedelta(seconds=_STALE_QUEUED_HARD_THRESHOLD)).timestamp()
            _selector_hard_reason = (
                f"[SELECTOR_UNCLAIMED] selector 池在 {_STALE_QUEUED_HARD_THRESHOLD}s 内未被任何引擎认领"
                f"（可达但无 claimer 领取），任务停止派发（Issue #3635 排队超时安全网）")
            _sel_repo_sets: dict = {}
            if _ids_selector:
                try:
                    from src.domains.runtime.engine.engine_select import (
                        _all_engines_snapshot as _aes_snap, _repo_scope_names as _rsn_names)
                    for _m in _aes_snap():
                        if (_m.get("credential_id") or 0) and (_m.get("scope") or "").strip().lower() == "repo":
                            _rsn_names(_m.get("credential_id"), _m.get("owner_id"), _sel_repo_sets)
                except Exception as _e_rs:
                    log.warning(f"_check_stale_queued_tasks: repo set presolve failed: {_e_rs}")
                    _sel_repo_sets = {}
            with _stale_read_cursor() as c:
                try:
                    for _row_sel in _iter_locked_rows(_ids_selector, _fetch_selector_row):
                        (tid, psel, task_tag, task_repo, task_uid,
                         _t_created, _t_serial, _sel_runtime_id) = _row_sel
                        try:
                            _sel = json.loads(psel)
                        except Exception:
                            continue
                        if not isinstance(_sel, dict) or not (_sel.get("tags") or []):
                            continue
                        _holder = _session_serial_holder(c, tid)
                        if _holder is None:
                            continue
                        if _holder:
                            _stale_queued_write(
                                tid, lambda wc: _mark_waiting_serialized_session(wc, tid, _holder))
                            continue
                        from src.domains.runtime.engine.engine_select import selector_enqueue_failure_reason as _sefr
                        _reason = ""
                        try:
                            _reason = _sefr(_sel, task_tag or "", repo_key=task_repo or "",
                                            user_id=task_uid or 0, repo_sets=_sel_repo_sets)
                        except Exception as _re:
                            log.warning(f"_check_stale_queued_tasks: selector reason failed for {tid}: {_re}")
                        try:
                            _reachable = _check_pool_selector_reachable(
                                _sel, task_tag or "", repo_key=task_repo or "", task_user_id=task_uid or 0,
                                repo_set_cache=_sel_repo_sets)
                        except Exception as _rc:
                            log.warning(f"_check_stale_queued_tasks: selector reachable check failed for {tid}: {_rc}")
                            _reachable = False
                        _sel_baseline = _hard_baseline_epoch(_t_created, _t_serial)
                        _sel_hard_expired = (_sel_baseline is not None
                                             and _sel_baseline <= _hard_cutoff_epoch)
                        if not _reason or _reachable:
                            if not _sel_hard_expired:
                                continue
                            _gd = "disabled"
                            _sel_note = ""
                            if _reachable:
                                try:
                                    _sel_bucket = _classify_selector_unclaimed_reason(
                                        c, _sel, task_tag or "", repo_key=task_repo or "",
                                        task_user_id=task_uid or 0, repo_sets=_sel_repo_sets)
                                except Exception as _bs:
                                    log.warning(f"_check_stale_queued_tasks: selector bucket "
                                                f"failed for {tid}: {_bs}")
                                    _sel_bucket = ""
                                if _sel_bucket == "unclaimed":
                                    if _server_claim_compensation(c, tid, "selector"):
                                        continue
                                    _gd = _unclaimed_grace_decision(c, tid, "selector")
                                    if _gd in ("granted", "waiting"):
                                        continue
                                elif _sel_bucket == "all_busy":
                                    try:
                                        _sel_ids = _selector_candidate_engine_ids(
                                            _sel, task_tag or "", repo_key=task_repo or "",
                                            task_user_id=task_uid or 0, repo_sets=_sel_repo_sets)
                                        _skip, _sel_note = _evaluate_all_busy_grace(
                                            c, tid, _sel_ids, "selector", task_tag or "")
                                    except Exception as _ab:
                                        log.warning(f"_check_stale_queued_tasks: selector all_busy "
                                                    f"grace decision failed for {tid}: {_ab}")
                                        _skip, _sel_note = False, ""
                                    if _skip:
                                        continue
                            if _gd == "exhausted":
                                _sel_recoverable = int(_sel_runtime_id or 0) <= 0
                                if not _sel_recoverable:
                                    _sel_recoverable = (
                                        _UNCLAIMED_SERVER_PICK_MARKER
                                        in (_read_task_errors(c, tid) or ""))
                                if _sel_recoverable and _UNCLAIMED_REQUEUE_ENABLED:
                                    try:
                                        _sel_ids_rec = _selector_candidate_engine_ids(
                                            _sel, task_tag or "", repo_key=task_repo or "",
                                            task_user_id=task_uid or 0,
                                            repo_sets=_sel_repo_sets)
                                    except Exception as _sr:
                                        log.warning(f"_check_stale_queued_tasks: selector recover "
                                                    f"candidates failed for {tid}: {_sr}")
                                        _sel_ids_rec = []
                                    _wc_recover = _rt_db.cursor()
                                    try:
                                        _sel_recovered = _broadcast_unclaimed_recover(
                                            _wc_recover, tid, "selector", _sel_ids_rec, task_tag or "",
                                            task_repo or "", task_uid or 0,
                                            require_broadcast=True)
                                    finally:
                                        try:
                                            _wc_recover.close()
                                        except Exception:
                                            pass
                                    if _sel_recovered:
                                        continue
                                _stale_queued_write(
                                    tid, lambda wc: _fail_task_selector(
                                        wc, tid, _selector_hard_reason + "；"
                                        + _UNCLAIMED_GRACE_EXHAUSTED_NOTE))
                                continue
                            if _sel_note:
                                _stale_queued_write(
                                    tid, lambda wc: _fail_task_selector(
                                        wc, tid, _selector_hard_reason + "；" + _sel_note))
                                continue
                            _stale_queued_write(
                                tid, lambda wc: _fail_task_selector(wc, tid, _selector_hard_reason))
                            continue
                        if _pool_tag_capability_empty(c, task_tag or ""):
                            _record_task_pool_tag_empty(
                                task_tag or "", task_repo or "", "tag_map_empty")
                            _stale_queued_write(
                                tid, lambda wc: _fail_task_selector(
                                    wc, tid,
                                    f"{_reason}；原因=池内不存在任何绑定该标签的引擎（tag_map_empty），"
                                    f"任务停止派发（Issue #7400 排队超时安全网）"))
                            continue
                        _stale_queued_write(
                            tid, lambda wc: _fail_task_selector(wc, tid, _reason))
                except Exception as _se1208:
                    log.warning(f"_check_stale_queued_tasks: selector sweep failed: {_se1208}")
                try:
                    from src.kernel import chat_queue_metrics as _cq_metrics_4742
                    for _row_chat in _iter_locked_rows(_ids_chat, _fetch_chat_row):
                        tid, rid, tuid = _row_chat
                        _reason_4742 = ""
                        try:
                            _reason_4742 = _runtime_claimable_reason_locked(c, rid)
                        except Exception as _re4742:
                            log.warning(f"_check_stale_queued_tasks: chat claimable check "
                                        f"failed for {tid}: {_re4742}")
                        if not _reason_4742:
                            _cq_metrics_4742.record_unclaimed_once("stale_wait", tid)
                            continue
                        _stale_queued_write(
                            tid, lambda wc: _fail_task_chat_unclaimed(
                                wc, tid, rid, _reason_4742, _STALE_QUEUED_THRESHOLD))
                        _cq_metrics_4742.record_unclaimed_once("stale_failed", tid)
                except Exception as _se4742:
                    log.warning(f"_check_stale_queued_tasks: chat empty-binding sweep failed: {_se4742}")
                if not _ids_bound:
                    return
                for _row_bound in _iter_locked_rows(_ids_bound, _fetch_bound_row):
                    (tid, peids, task_tag, task_repo, task_uid,
                     task_created, task_serial, task_exp,
                     task_runtime_id, task_source, task_evseq) = _row_bound
                    _holder = _session_serial_holder(c, tid)
                    if _holder is None:
                        continue
                    if _holder:
                        _stale_queued_write(
                            tid, lambda wc: _mark_waiting_serialized_session(wc, tid, _holder))
                        continue
                    try:
                        _engine_ids = _json.loads(peids) if peids else []
                    except Exception:
                        _engine_ids = []
                    if not _engine_ids:
                        continue
                    _directed = (int(task_runtime_id or 0) > 0
                                 or (task_source or "") == "directed")
                    _explicit_pool = (not _directed
                                      and (task_source or "") != "auto")
                    _require_broadcast = not _directed
                    _reach_require_broadcast = _require_broadcast and not _explicit_pool
                    _baseline_epoch = _hard_baseline_epoch(task_created, task_serial)
                    _created_epoch = _parse_dt(task_created)
                    _stale_eligible = (_created_epoch is None
                                       or _created_epoch <= _stale_cutoff_epoch)
                    _scene_id = ""
                    if task_evseq:
                        try:
                            c.execute("SELECT scene_id FROM events WHERE seq=?", (task_evseq,))
                            _sr = c.fetchone()
                            _scene_id = (_sr[0] or "") if _sr else ""
                        except Exception as _se5512:
                            log.warning(f"_check_stale_queued_tasks: scene lookup failed for {tid}: {_se5512}")
                    _binding_status = ""
                    if _scene_id:
                        try:
                            from src.domains.runtime.engine.binding_health import (
                                UNBOUND as _UNBOUND, scene_binding_state as _sbs)
                            _bstate = _sbs(_scene_id, task_tag or "", repo_key=task_repo or "",
                                           user_id=task_uid or 0)
                            _binding_status = _bstate.get("status") or ""
                            if _binding_status == _UNBOUND:
                                if (_baseline_epoch is None
                                        or _baseline_epoch <= _ff_cutoff_epoch):
                                    log.warning(f"_check_stale_queued_tasks: task {tid} scene binding unbound "
                                                f"(scene={_scene_id}, agent={task_tag}) -> fast fail (Issue #5512)")
                                    _stale_queued_write(
                                        tid, lambda wc: _fail_task_binding_unbound(
                                            wc, tid, _bstate, repo_key=task_repo or "",
                                            agent_type=task_tag or ""))
                                    continue
                                continue
                        except Exception as _be5512:
                            log.warning(f"_check_stale_queued_tasks: binding state check failed for {tid}: {_be5512}")
                    if (_baseline_epoch is not None and _baseline_epoch <= _ff_cutoff_epoch
                            and _binding_status in ("", "bound", "partial", "no_binding")):
                        try:
                            from src.domains.runtime.engine.binding_health import (
                                unclaimed_evidence_threshold as _uet6990)
                            _bind_bucket = _classify_unclaimed_reason(
                                c, _engine_ids, task_tag or "", repo_key=task_repo or "",
                                task_user_id=task_uid or 0, require_broadcast=_require_broadcast)
                            if _bind_bucket == "unclaimed":
                                _bind_thr = _uet6990()
                                _bind_streak = _consecutive_unclaimed_streak_by_binding(
                                    c, _engine_ids, task_tag or "",
                                    limit=max(_bind_thr + 1, 10))
                                if _bind_streak >= _bind_thr:
                                    log.warning(
                                        f"_check_stale_queued_tasks: "
                                        f"{_binding_key(_engine_ids)} agent={task_tag or '-'} "
                                        f"{_bind_streak} consecutive unclaimed (>= {_bind_thr}), "
                                        f"reason={_bind_bucket}; binding kept (Issue #6990)")
                        except Exception as _bs5512:
                            log.warning(f"_check_stale_queued_tasks: binding-never-claim check "
                                        f"failed for {tid}: {_bs5512}")
                    if not _stale_eligible:
                        continue
                    _reachable = _check_pool_engines_reachable(
                        _engine_ids, task_tag or "", task_repo or "", task_user_id=task_uid or 0,
                        require_broadcast=_reach_require_broadcast)
                    _has_healthy = _check_pool_has_healthy(_engine_ids)
                    _hard_expired = (_baseline_epoch is not None
                                     and _baseline_epoch <= _hard_cutoff_epoch)
                    if _has_healthy:
                        if not _reachable:
                            if _resolve_stale_broadcast_disabled(
                                    c, tid, _engine_ids, task_tag, task_repo, task_uid,
                                    task_source, _require_broadcast, not _directed,
                                    explicit=_explicit_pool, hard_expired=_hard_expired):
                                continue
                            log.warning(f"_check_stale_queued_tasks: engine(s) {_engine_ids} healthy by score "
                                        f"but physically unreachable -> fail task {tid} (Issue #1487)")
                            _stale_queued_write(
                                tid, lambda wc: _fail_task_pool_unreachable(
                                    wc, tid, _engine_ids, task_tag or "",
                                    repo_key=task_repo or "", task_user_id=task_uid or 0,
                                    note="健康分达标但物理不可达", explicit=_explicit_pool))
                            continue
                        if not _hard_expired:
                            continue
                        _bucket = _classify_unclaimed_reason(
                            c, _engine_ids, task_tag or "",
                            repo_key=task_repo or "", task_user_id=task_uid or 0,
                            require_broadcast=_require_broadcast)
                        _note = ""
                        if _bucket == "unclaimed":
                            if _server_claim_compensation(c, tid, "id"):
                                continue
                            _gd = _unclaimed_grace_decision(c, tid, "id")
                            if _gd in ("granted", "waiting"):
                                continue
                            if _gd == "exhausted":
                                _note = _UNCLAIMED_GRACE_EXHAUSTED_NOTE
                                if _scene_id:
                                    try:
                                        from src.domains.runtime.engine.binding_health import (
                                            unclaimed_evidence_threshold as _uet6990)
                                        _thr = _uet6990()
                                        _streak = _consecutive_unclaimed_streak(
                                            c, _scene_id, task_tag or "",
                                            limit=max(_thr + 1, 10))
                                        if _streak >= _thr:
                                            log.warning(
                                                f"_check_stale_queued_tasks: scene={_scene_id} "
                                                f"agent={task_tag} {_streak} consecutive unclaimed "
                                                f"(>= {_thr}); binding kept (Issue #6990)")
                                    except Exception as _dg5512:
                                        log.warning(f"_check_stale_queued_tasks: unclaimed evidence "
                                                    f"check failed for {tid}: {_dg5512}")
                        elif _bucket == "all_busy":
                            _skip, _note = _evaluate_all_busy_grace(
                                c, tid, _engine_ids, "id", task_tag or "")
                            if _skip:
                                continue
                        log.warning(f"_check_stale_queued_tasks: task {tid} queued past hard window "
                                    f"({_STALE_QUEUED_HARD_THRESHOLD}s) with reachable pool -> fail (Issue #3635)")
                        _stale_queued_write(
                            tid, lambda wc: _fail_task_pool_unclaimed(
                                wc, tid, _engine_ids, task_tag or "",
                                waited_seconds=_STALE_QUEUED_HARD_THRESHOLD,
                                repo_key=task_repo or "",
                                task_user_id=task_uid or 0,
                                note=_note,
                                explicit=_explicit_pool,
                                require_broadcast=_require_broadcast,
                                broadcast=(not _directed)))
                        continue
                    if _reachable:
                        log.info(f"_check_stale_queued_tasks: engine(s) {_engine_ids} unhealthy but reachable, "
                                 f"wait window elapsed -> fail task {tid} (grape#253)")
                        _stale_queued_write(
                            tid, lambda wc: _fail_task_pool_unhealthy(
                                wc, tid, _engine_ids, _STALE_QUEUED_THRESHOLD,
                                explicit=_explicit_pool))
                    else:
                        _stale_queued_write(
                            tid, lambda wc: _fail_task_pool_unreachable(
                                wc, tid, _engine_ids, task_tag or "",
                                repo_key=task_repo or "", task_user_id=task_uid or 0,
                                explicit=_explicit_pool))
    except Exception as e:
        log.warning(f"_check_stale_queued_tasks failed: {e}")


try:
    _CAPACITY_PIN_RELEASE_S = float(
        os.environ.get("SANDBOX_CAPACITY_PIN_RELEASE_S", "300") or 300)
except (TypeError, ValueError):
    _CAPACITY_PIN_RELEASE_S = 300.0


def _release_capacity_pinned_tasks() -> dict:
    cutoff = (datetime.now(timezone.utc) - timedelta(
        seconds=max(30.0, float(_CAPACITY_PIN_RELEASE_S)))).isoformat()
    scanned = 0
    released = 0
    from src.kernel.db_registry import cursor_for as _cursor_for
    from src.domains.runtime.engine import sandbox_capacity as _sc
    try:
        with _cursor_for("runtime") as c:
            c.execute(
                "SELECT t.id, t.runtime_id, COALESCE(t.agent_type,''), "
                "COALESCE(t.pool_agent_type,''), COALESCE(r.runtime_type,''), "
                "COALESCE(r.runtime_info,'{}') "
                "FROM agent_tasks t JOIN agent_runtimes r ON r.id = t.runtime_id "
                "WHERE t.status='queued' AND t.runtime_id>0 AND t.created_at <= ?",
                (cutoff,))
            rows = c.fetchall() or []
    except Exception as _e:
        log.warning(f"release capacity-pinned tasks: scan failed: {_e}")
        return {"scanned": 0, "released": 0}
    decisions = []
    _block_cache: dict = {}
    for tid, rid, agent_type, pool_agent_type, rtype, rinfo in rows:
        scanned += 1
        _pid = _sc.provider_id_of(rinfo)
        if str(rtype or "").strip().lower() != "cloud" or not _pid:
            continue
        if _pid not in _block_cache:
            try:
                _block_cache[_pid] = _sc.claim_capacity_block(rid, rtype, rinfo)
            except Exception as _e:
                log.warning(f"release capacity-pinned tasks: capacity check failed "
                            f"for provider {_pid}: {_e}")
                _block_cache[_pid] = (False, "")
                continue
        blocked, _detail = _block_cache[_pid]
        if not blocked:
            continue
        decisions.append((tid, rid, pool_agent_type or agent_type or "", _detail))
    if not decisions:
        return {"scanned": scanned, "released": 0}
    with db_lock:
        c = _rt_db.cursor()
        for tid, rid, _fill, _detail in decisions:
            try:
                c.execute(
                    "UPDATE agent_tasks SET runtime_id=0, "
                    "pool_agent_type=CASE WHEN COALESCE(pool_agent_type,'')='' THEN ? "
                    "ELSE pool_agent_type END, "
                    "pool_tag=CASE WHEN COALESCE(pool_tag,'')='' THEN ? ELSE pool_tag END, "
                    "result_text=COALESCE(NULLIF(result_text,''), ?) "
                    "WHERE id=? AND status='queued' AND runtime_id=?",
                    (_fill, _fill, f"[released] bound engine {rid} provider capacity full "
                     f"for >{int(max(30.0, _CAPACITY_PIN_RELEASE_S))}s at "
                     f"{datetime.now(timezone.utc).isoformat()}; released to pool", tid, rid))
            except Exception as _e:
                log.warning(f"release capacity-pinned task {tid}: update failed: {_e}")
                continue
            if c.rowcount:
                released += 1
                log.info(f"_release_capacity_pinned_tasks: task {tid} released to pool "
                         f"(engine {rid} provider capacity full: {_detail})")
        if released:
            _rt_db.commit()
    return {"scanned": scanned, "released": released}


_SESSION_TOKEN_LOCK_TIMEOUT = 10
_SESSION_TOKEN_RENEW_WINDOW: int | None = (
    int(os.environ["GRAPE_SESSION_TOKEN_RENEW_WINDOW"])
    if (os.environ.get("GRAPE_SESSION_TOKEN_RENEW_WINDOW") or "").strip()
    else None)


def _session_token_remaining(token: str) -> int | None:
    if not token:
        return None
    try:
        from src.kernel.auth_sdk.auth_token import inspect_session_token
        state = inspect_session_token(token) or {}
        if state.get("status") != "valid":
            return None
        exp = int(state.get("expires_at") or 0)
        if not exp:
            return None
        return max(0, exp - int(time.time()))
    except Exception:
        return None
_lock_conn_state: dict = {"conn": None, "guard": threading.Lock()}

class _TaskTokenLockSkipped(Exception):
    pass


def _locked_connection():
    conn = _lock_conn_state.get("conn")
    if conn is not None:
        try:
            cur = conn.cursor()
            cur.execute("SELECT 1")
            cur.fetchone()
            return conn
        except Exception as e:
            log.warning(f"sync_task_session_token: lock conn unhealthy, reconnecting: {e}")
            try:
                conn.close()
            except Exception:
                pass
            _lock_conn_state["conn"] = None
    factory = getattr(db, "dedicated_connection", None)
    if factory is None:
        log.warning("sync_task_session_token: mysql backend without dedicated_connection; "
                    "cannot serialize cross-process token rotation")
        return None
    try:
        conn = factory()
    except Exception as e:
        log.warning(f"sync_task_session_token: dedicated lock conn failed: {e}")
        return None
    _lock_conn_state["conn"] = conn
    return conn


def _session_token_lock_name(task_id: str) -> str:
    dbname = "default"
    try:
        from src.kernel.mysql_compat import mysql_config
        dbname = (mysql_config().get("database") or "default")
    except Exception:
        pass
    return ("grape_sess_tk_%s_%s" % (task_id, dbname))[:64]


def _acquire_task_token_lock(task_id: str):
    guard = _lock_conn_state["guard"]
    if not guard.acquire(timeout=_SESSION_TOKEN_LOCK_TIMEOUT):
        log.warning("sync_task_session_token: in-process token lock busy; fail closed without rotating")
        return None, ""
    try:
        dconn = _locked_connection()
        if dconn is None:
            guard.release()
            return None, ""
        lock_name = _session_token_lock_name(task_id)
        try:
            cur = dconn.cursor()
            cur.execute("SELECT GET_LOCK(%s, %s)", (lock_name, _SESSION_TOKEN_LOCK_TIMEOUT))
            row = cur.fetchone()
            if not row or row[0] != 1:
                log.warning(f"sync_task_session_token: mysql named lock not acquired ({lock_name}); "
                            "fail closed without rotating")
                guard.release()
                return None, ""
            return dconn, lock_name
        except Exception as e:
            log.warning(f"sync_task_session_token: mysql named lock error ({lock_name}): {e}")
            _drop_locked_connection()
            guard.release()
            return None, ""
    except Exception:
        guard.release()
        raise


def apply_synced_session_token(task: dict, token: str) -> bool:
    if not isinstance(task, dict) or not token:
        return False
    env = task.get("env_extra")
    if not isinstance(env, dict):
        return False
    env["GRAPE_SESSION_TOKEN"] = token
    return True


def sync_task_session_token(task_id: str, force: bool = False,
                            renew_window: int | None = 0) -> str:
    if not task_id:
        return ""
    from src.kernel.auth_sdk.auth_token import verify_session_token, rotate_session_token
    from src.kernel.session_manager import _is_mysql_backend
    is_mysql = _is_mysql_backend()
    lock_conn, lock_name = (None, "")
    if is_mysql:
        lock_conn, lock_name = _acquire_task_token_lock(task_id)
        if lock_conn is None:
            return ""
    try:
        with db_lock:
            c = _rt_db.cursor()
            try:
                if is_mysql:
                    row = c.execute(
                        "SELECT repo_key, agent_type, user_id, env_extra, status FROM agent_tasks WHERE id=?",
                        (task_id,),
                    ).fetchone()
                else:
                    try:
                        c.execute("BEGIN IMMEDIATE")
                    except Exception as e:
                        if "within a transaction" in str(e).lower():
                            raise _TaskTokenLockSkipped(str(e))
                        raise
                    row = c.execute(
                        "SELECT repo_key, agent_type, user_id, env_extra, status FROM agent_tasks WHERE id=?",
                        (task_id,),
                    ).fetchone()
                if not row:
                    _rt_db.commit()
                    return ""
                if str(row[4] or "") in TASK_TERMINAL_STATUSES:
                    _rt_db.commit()
                    return ""
                repo_key, agent_type = (row[0] or ""), (row[1] or "")
                try:
                    user_id = int(row[2] or 0)
                except (TypeError, ValueError):
                    user_id = 0
                _raw_env = row[3]
                try:
                    from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
                    env = (decrypt_env_extra(
                        _raw_env, task_id=task_id, plaintext_policy="report",
                        agent_type=agent_type)
                           if _raw_env else {})
                except Exception as _env_e:
                    log.error(f"sync_task_session_token: env_extra 解析失败 task={task_id}: {_env_e}")
                    env = {}
                if not isinstance(env, dict):
                    env = {}
                if _raw_env and not env:
                    log.error("sync_task_session_token: env_extra 不可读（信封解密为空），"
                              f"task={task_id} 拒绝回写以免抹平任务环境快照")
                    _rt_db.commit()
                    return ""
                if not repo_key or not agent_type:
                    _rt_db.commit()
                    return ""

                snapshot_token = str(env.get("GRAPE_SESSION_TOKEN") or "")
                info = verify_session_token(snapshot_token) if snapshot_token else None
                from src.kernel.auth_sdk.auth_token import session_token_matches_task as _token_matches_task
                token_ok = _token_matches_task(info, task_id, repo_key, agent_type)
                if token_ok and not force:
                    if renew_window and renew_window > 0:
                        _remain = _session_token_remaining(snapshot_token)
                        if _remain is not None and _remain >= int(renew_window):
                            _rt_db.commit()
                            return snapshot_token
                        log.info(f"sync_task_session_token: task {task_id} token "
                                 f"expiring in {_remain}s (< {renew_window}s), rotate")
                    else:
                        _rt_db.commit()
                        return snapshot_token

                new_token = rotate_session_token(
                    session_key=task_id, repo_key=repo_key,
                    agent_type=agent_type, user_id=user_id, commit=False)
                env["GRAPE_SESSION_TOKEN"] = new_token
                try:
                    from src.domains.runtime.engine.env_extra_security import (
                        record_env_extra_write_refused)
                    _sealed_env = _encrypt_env_extra_for_write(env)
                except Exception as _enc_e:
                    try:
                        record_env_extra_write_refused()
                    except Exception:
                        pass
                    try:
                        _rt_db.rollback()
                    except Exception as _swallow_e:
                        log.warning(f"sync_task_session_token: swallowed exception: {_swallow_e}")
                        _record_swallowed("service.sync_task_session_token")
                    try:
                        from src.kernel.auth_sdk.auth_token import revoke_session_token
                        revoke_session_token(task_id)
                    except Exception as _rvk_e:
                        log.debug(f"sync_task_session_token: 撤销新签发 token 失败 task={task_id}: {_rvk_e}")
                    log.error("sync_task_session_token: env_extra 加密失败，拒绝明文回写并判定任务失败"
                              f"（已撤销本次轮换签发的 token） task={task_id}: {_enc_e}")
                    return ""
                c.execute(
                    "UPDATE agent_tasks SET env_extra=? WHERE id=?",
                    (_sealed_env, task_id),
                )
                _rt_db.commit()
                return new_token
            except _TaskTokenLockSkipped as e:
                log.warning(f"sync_task_session_token: sqlite write lock unavailable for {task_id}: {e}")
                return ""
            except Exception as e:
                try:
                    _rt_db.rollback()
                except Exception as _swallow_e:
                    log.warning(f"sync_task_session_token: swallowed exception: {_swallow_e}")
                    _record_swallowed("service.sync_task_session_token")
                log.warning(f"sync_task_session_token: sync failed for {task_id}: {e}")
                return ""
    finally:
        if lock_conn is not None:
            _release_task_token_lock(lock_conn, lock_name)


def prepare_task_session_token_for_env(task_id: str, env: dict) -> str:
    token = sync_task_session_token(task_id, renew_window=_SESSION_TOKEN_RENEW_WINDOW)
    if token:
        env["GRAPE_SESSION_TOKEN"] = token
        return token
    env.pop("GRAPE_SESSION_TOKEN", None)
    if task_id:
        _persist_task_diagnostic(task_id, _token_diag_entry(
            SESSION_TOKEN_PREFLIGHT_FAILED,
            f"session token sync returned empty for task env dispatch task={task_id}"))
    log.error(f"task env session token preflight failed task={task_id}: "
              "GRAPE_SESSION_TOKEN cleared and session start will be blocked")
    return ""


def renew_task_session_token(task_id: str, *, force: bool = True,
                             renew_window: int | None = _SESSION_TOKEN_RENEW_WINDOW) -> dict:
    if not task_id:
        return {"ok": False, "task_id": "", "token": "", "expires_at": 0,
                "status": "", "reason": "missing_task_id"}
    token = sync_task_session_token(task_id, force=force, renew_window=renew_window)
    if not token:
        return {"ok": False, "task_id": task_id, "token": "", "expires_at": 0,
                "status": "", "reason": "sync_failed"}
    from src.kernel.auth_sdk.auth_token import inspect_session_token
    state = inspect_session_token(token) or {}
    return {"ok": True, "task_id": task_id, "token": token,
            "expires_at": int(state.get("expires_at") or 0),
            "status": str(state.get("status") or "")}
def _read_task_env_extra_for_clear(c, task_id: str, is_mysql: bool):
    if is_mysql:
        row = c.execute(
            "SELECT env_extra, repo_key, agent_type FROM agent_tasks WHERE id=?",
            (task_id,)).fetchone()
    else:
        try:
            c.execute("BEGIN IMMEDIATE")
        except Exception as e:
            if "within a transaction" in str(e).lower():
                raise _TaskTokenLockSkipped(str(e))
            raise
        row = c.execute(
            "SELECT env_extra, repo_key, agent_type FROM agent_tasks WHERE id=?",
            (task_id,)).fetchone()
    if not row:
        return None
    return row[0], row[1] or "", row[2] or ""
def _snapshot_token_is_valid_new(snapshot_token: str, task_id: str,
                                  task_repo_key: str, task_agent_type: str) -> bool:
    from src.kernel.auth_sdk.auth_token import (
        session_token_matches_task, verify_session_token)
    return session_token_matches_task(
        verify_session_token(snapshot_token), task_id, task_repo_key, task_agent_type)
def _cas_clear_snapshot_token(c, task_id: str, env: dict, raw) -> str:
    env.pop("GRAPE_SESSION_TOKEN", None)
    sealed = _encrypt_env_extra_for_write(env)
    c.execute(
        "UPDATE agent_tasks SET env_extra=? WHERE id=? AND env_extra=?",
        (sealed, task_id, raw))
    changed = (getattr(c, "rowcount", 0) or 0) > 0
    if changed:
        _rt_db.commit()
        return "cleared"
    _rt_db.rollback()
    return "not_cleared"
def _clear_task_session_token_snapshot(task_id: str) -> str:
    if not task_id:
        return "not_cleared"
    from src.kernel.session_manager import _is_mysql_backend
    from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
    is_mysql = _is_mysql_backend()
    lock_conn, lock_name = (None, "")
    if is_mysql:
        lock_conn, lock_name = _acquire_task_token_lock(task_id)
        if lock_conn is None:
            log.warning(f"reissue: clear snapshot skipped (lock unavailable) task={task_id}")
            return "not_cleared"
    try:
        with db_lock:
            c = _rt_db.cursor()
            try:
                row = _read_task_env_extra_for_clear(c, task_id, is_mysql)
            except _TaskTokenLockSkipped as e:
                log.warning(f"reissue: clear snapshot lock unavailable task={task_id}: {e}")
                return "not_cleared"
            if row is None:
                _rt_db.commit()
                return "absent"
            raw, task_repo_key, task_agent_type = row
            try:
                env = decrypt_env_extra(raw, task_id=task_id, plaintext_policy="report") \
                    if raw else {}
            except Exception as e:
                log.warning(f"reissue: env_extra decrypt failed task={task_id}: {e}")
                _rt_db.commit()
                return "not_cleared"
            if not isinstance(env, dict) or not env:
                _rt_db.commit()
                return "not_cleared"
            snapshot_token = str(env.get("GRAPE_SESSION_TOKEN") or "")
            if not snapshot_token:
                _rt_db.commit()
                return "absent"
            if _snapshot_token_is_valid_new(snapshot_token, task_id,
                                             task_repo_key, task_agent_type):
                _rt_db.commit()
                return "kept"
            return _cas_clear_snapshot_token(c, task_id, env, raw)
    except Exception as e:
        try:
            _rt_db.rollback()
        except Exception as _swallow_e:
            log.warning(f"_clear_task_session_token_snapshot: swallowed exception: {_swallow_e}")
            _record_swallowed("service._clear_task_session_token_snapshot")
        log.warning(f"reissue: clear snapshot token failed task={task_id}: {e}")
        return "not_cleared"
    finally:
        if lock_conn is not None:
            _release_task_token_lock(lock_conn, lock_name)
def reissue_task_session_token(task_id: str, *, clear_on_failure: bool = True) -> dict:
    if not task_id or task_id == "(new)":
        return {"ok": False, "token": "", "snapshot": "not_cleared",
                "reason": "missing_task_id"}
    try:
        token = sync_task_session_token(task_id, force=True)
    except Exception as e:
        log.warning(f"reissue: task {task_id} session token sync raised: {e}")
        if not clear_on_failure:
            return {"ok": False, "token": "", "snapshot": "skipped_clear",
                    "reason": str(e)}
        snapshot = _clear_task_session_token_snapshot(task_id)
        _persist_task_diagnostic(task_id, _token_diag_entry(
            SESSION_TOKEN_REISSUE_FAILED,
            f"session token reissue raised for task {task_id}; "
            f"snapshot={snapshot}: {e}"))
        log.warning(f"reissue: task {task_id} session token sync raised; "
                    f"snapshot token {snapshot}")
        return {"ok": False, "token": "", "snapshot": snapshot, "reason": str(e)}
    if token:
        log.info(f"reissue: task {task_id} session token reissued")
        return {"ok": True, "token": token, "snapshot": "reissued", "reason": ""}
    if not clear_on_failure:
        log.warning(f"reissue: task {task_id} session token reissue failed "
                    f"(snapshot=skipped_clear)")
        return {"ok": False, "token": "", "snapshot": "skipped_clear",
                "reason": "sync_failed"}
    snapshot = _clear_task_session_token_snapshot(task_id)
    _persist_task_diagnostic(task_id, _token_diag_entry(
        SESSION_TOKEN_REISSUE_FAILED,
        f"session token reissue returned empty after requeue for task {task_id}; "
        f"snapshot={snapshot}"))
    log.warning(f"reissue: task {task_id} session token reissue failed; "
                f"snapshot token {snapshot}")
    return {"ok": False, "token": "", "snapshot": snapshot, "reason": "sync_failed"}


def session_token_for_execution(task_id: str, *, session_key_fallback: str,
                                repo_key: str, agent_type: str,
                                user_id: int = 0) -> str:
    if task_id:
        token = sync_task_session_token(task_id, renew_window=_SESSION_TOKEN_RENEW_WINDOW)
        if token:
            return token
        if get_task(task_id) is not None:
            log.warning(f"session_token_for_execution: task {task_id} snapshot sync failed; "
                        "skip issuing an unpersisted token")
            return ""
        session_key = task_id
    else:
        session_key = session_key_fallback
    from src.kernel.auth_sdk.auth_token import issue_session_token
    return issue_session_token(
        session_key=session_key, repo_key=repo_key,
        agent_type=agent_type, user_id=user_id)


def reuse_or_issue_session_token(env, *, session_key, repo_key, agent_type,
                                 user_id=0, task_id="", scope="dispatch",
                                 context_log_level="warning"):
    if not (repo_key and agent_type):
        _reason = (f"session token not issued: missing dispatch context "
                   f"(repo_key={'set' if repo_key else 'empty'}, "
                   f"agent_type={'set' if agent_type else 'empty'})")
        _entry = _token_diag_entry(SESSION_TOKEN_CONTEXT_MISSING, _reason)
        _persist_task_diagnostic(task_id, _entry)
        _log = log.error if context_log_level == "error" else log.warning
        _log(f"{scope}: {_reason} (task={task_id or '-'}); continuing without "
             "GRAPE_SESSION_TOKEN, CLI falls back to GRAPE_AUTH_FILE/config")
        return _entry
    try:
        _uid = int(user_id or 0)
    except (TypeError, ValueError):
        _uid = 0
    try:
        _token = session_token_for_execution(
            task_id, session_key_fallback=session_key, repo_key=repo_key,
            agent_type=agent_type, user_id=_uid)
    except Exception as e:
        _reason = f"session token snapshot sync failed: {type(e).__name__}: {e}"
        _entry = _token_diag_entry(SESSION_TOKEN_ISSUE_FAILED, _reason)
        _persist_task_diagnostic(task_id, _entry)
        log.error(f"{scope}: {_reason} (task={task_id or '-'} repo={repo_key} "
                  f"agent={agent_type}); continuing without GRAPE_SESSION_TOKEN")
        return _entry
    if not _token:
        _reason = ("session token snapshot sync returned empty "
                   f"(task={task_id or '-'} repo={repo_key} agent={agent_type})")
        _entry = _token_diag_entry(SESSION_TOKEN_ISSUE_FAILED, _reason)
        _persist_task_diagnostic(task_id, _entry)
        log.error(f"{scope}: {_reason}; continuing without GRAPE_SESSION_TOKEN")
        return _entry
    env["GRAPE_SESSION_TOKEN"] = _token
    env["GRAPE_CLI_MODE"] = "WORKER"
    return None


def reuse_or_issue_session_token_safe(env, *, log_scope, **kwargs):
    try:
        return reuse_or_issue_session_token(env, **kwargs)
    except Exception as e:
        log.error(f"{log_scope}: session token reuse hook failed: {e}")
        return None


def _release_task_token_lock(dconn, lock_name: str):
    try:
        cur = dconn.cursor()
        cur.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))
        cur.fetchone()
    except Exception as e:
        log.warning(f"sync_task_session_token: release lock {lock_name} failed (conn drop will release): {e}")
        _drop_locked_connection()
    finally:
        try:
            _lock_conn_state["guard"].release()
        except RuntimeError:
            pass


def _drop_locked_connection():
    conn = _lock_conn_state.get("conn")
    _lock_conn_state["conn"] = None
    if conn is not None:
        try:
            conn.close()
        except Exception as _e:
            log.debug(f"service: locked connection close failed on discard: {_e}")

