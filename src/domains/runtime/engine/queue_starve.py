from __future__ import annotations

import contextlib
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.bulk_read import SQL_IN_TERMS
from src.kernel.db_errors import DB_ERRORS
from src.kernel.user_ids import has_user_id, norm_uid

REASON_NO_TAG_CAPABILITY = "no_tag_capability"
REASON_NO_SCOPE_COVERAGE = "no_scope_coverage"
REASON_BROADCAST_DISABLED = "broadcast_disabled"
REASON_ALL_BUSY = "all_busy"
REASON_WAIT_WARN = "queue_wait_warn"

REASON_WAIT_TIMEOUT = "queue_wait_timeout"

DEFAULT_WARN_SECONDS = 900
DEFAULT_CANCEL_SECONDS = 1800
DEFAULT_MIN_AGE_SECONDS = 120

_WARN_MARKER = "queue_starved_warn_at="

_STRUCTURAL_REASONS = (REASON_NO_TAG_CAPABILITY, REASON_NO_SCOPE_COVERAGE)


def _env_flag(name: str, default: bool = True) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "off", "no")


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        v = int(float(raw))
    except Exception:
        return default
    return v if v > 0 else default


def gate_enabled() -> bool:
    return _env_flag("QUEUE_STARVED_GATE", True)


def sweep_enabled() -> bool:
    return _env_flag("QUEUE_STARVED_SWEEP", True)


def thresholds() -> tuple[int, int, int]:
    warn = _env_int("QUEUE_STARVED_WARN_SECONDS", DEFAULT_WARN_SECONDS)
    cancel = _env_int("QUEUE_STARVED_CANCEL_SECONDS", DEFAULT_CANCEL_SECONDS)
    if cancel < warn:
        cancel = warn
    return warn, cancel, _env_int("QUEUE_STARVED_MIN_AGE_SECONDS", DEFAULT_MIN_AGE_SECONDS)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class CandidateProbe:

    pool_tag: str
    repo_key: str = ""
    total_runtimes: int = 0
    tag_engines: int = 0
    scope_engines: int = 0
    broadcast_off_engines: int = 0
    reason_code: str = ""

    @property
    def structural(self) -> bool:
        return self.reason_code in _STRUCTURAL_REASONS

    def as_dict(self) -> dict:
        return {
            "pool_tag": self.pool_tag,
            "repo_key": self.repo_key,
            "total_runtimes": self.total_runtimes,
            "tag_engines": self.tag_engines,
            "scope_engines": self.scope_engines,
            "broadcast_off_engines": self.broadcast_off_engines,
            "reason_code": self.reason_code,
        }


def _safe_uid(value) -> tuple[int, str]:
    raw = str(value if value is not None else "").strip()
    try:
        return int(raw), raw
    except (TypeError, ValueError):
        return 0, raw


def _scope_covers(scope, owner_id, owner_name, repo_key: str, user_id,
                  uid_resolver=None, explicit_set: bool = False,
                  cred_id: int | None = None,
                  repo_keys_resolver=None) -> bool:
    scope = (scope or "global").strip().lower()
    owner_id = (owner_id or "").strip()
    owner_name = (owner_name or "").strip()
    if scope == "repo":
        from src.domains.runtime.public import (
            credential_repo_set_with_primary, normalize_repo_names, repo_set_excludes)
        from src.kernel.repo_key import from_repo_key, repo_key_claim_fold
        _repo_norm = repo_key_claim_fold((from_repo_key(repo_key or "") or "").strip())
        if not _repo_norm:
            return False
        _cid = int(cred_id or 0)
        _cache = None
        if _cid and repo_keys_resolver is not None:
            _own: set[str] = set()
            try:
                _own = normalize_repo_names(repo_keys_resolver(_cid))
            except DB_ERRORS as _e:
                log.error(f"queue_starve: scope covers repo set resolve failed "
                          f"cred={_cid}: {_e}")
            _primary = repo_key_claim_fold((from_repo_key(owner_id) or "").strip())
            if _primary:
                _own.add(_primary)
            _cache = {_cid: _own}
        _own_set = credential_repo_set_with_primary(_cid, owner_id, cache=_cache,
                                                    log_tag="queue_starve")
        return not repo_set_excludes(_own_set, _repo_norm)
    if scope == "user":
        if not owner_name or not has_user_id(user_id):
            return False
        if not explicit_set:
            return False
        if uid_resolver is None:
            return False
        # Issue #7463：两侧统一走 norm_uid（数字串转 int、UUID 原样），与认领侧同尺。
        _uid = norm_uid(uid_resolver(owner_name))
        _task = norm_uid(user_id)
        if not has_user_id(_uid) or not has_user_id(_task):
            return False
        return _uid == _task
    # global（含未知 scope）→ 可认领所有仓库
    return True


def probe_claim_candidates(cursor, *, pool_tag: str, repo_key: str = "",
                           user_id: int | str = 0,
                           engine_ids: list | None = None,
                           capacity_cache: dict | None = None,
                           repo_keys_cache: dict | None = None) -> CandidateProbe:
    tag = (pool_tag or "").strip().lower()
    if not tag:
        return CandidateProbe(pool_tag="", repo_key=repo_key or "")
    try:
        row = cursor.execute("SELECT COUNT(*) FROM agent_runtimes").fetchone()
        total = int(row[0] or 0) if row else 0
    except Exception as e:
        log.warning(f"queue_starve: runtime count probe failed: {e}")
        return CandidateProbe(pool_tag=tag, repo_key=repo_key or "")
    if total <= 0:
        return CandidateProbe(pool_tag=tag, repo_key=repo_key or "", total_runtimes=0)
    try:
        _cap_cnt = cursor.execute(
            "SELECT COUNT(*) FROM engine_capabilities WHERE enabled=1").fetchone()
        if int((_cap_cnt[0] if _cap_cnt else 0) or 0) <= 0:
            log.debug("queue_starve: capability table empty, treat as transient "
                      f"(tag={tag} repo={repo_key or '-'})")
            return CandidateProbe(pool_tag=tag, repo_key=repo_key or "",
                                  total_runtimes=total)
    except Exception as e:
        log.warning(f"queue_starve: capability count probe failed: {e}")
        return CandidateProbe(pool_tag=tag, repo_key=repo_key or "", total_runtimes=total)
    _sel_cols = "ec.runtime_id, rc.scope, rc.owner_id, rc.owner_name, rc.id"
    _from_sql = (
        "FROM engine_capabilities ec "
        "JOIN agent_runtimes ar ON ar.id = ec.runtime_id "
        "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
        "WHERE ec.enabled=1 AND (ec.tag=? OR ec.tag='all')")
    _id_args: tuple = ()
    _ids: list = []
    for _x in (engine_ids or []):
        try:
            _v = int(_x)
        except (TypeError, ValueError):
            continue
        if _v > 0 and _v not in _ids:
            _ids.append(_v)
    _ids.sort()
    if _ids:
        _from_sql += f" AND ec.runtime_id IN ({','.join('?' * len(_ids))})"
        _id_args = tuple(_ids)
    _sql_on = (f"SELECT DISTINCT {_sel_cols} {_from_sql} "
               "AND COALESCE(NULLIF(ar.broadcast_enabled, ''), 1) = 1")
    _sql_off = (f"SELECT DISTINCT {_sel_cols} {_from_sql} "
                "AND COALESCE(NULLIF(ar.broadcast_enabled, ''), 1) = 0")
    try:
        _rows_on = cursor.execute(_sql_on, (tag, *_id_args)).fetchall()
        _rows_off = cursor.execute(_sql_off, (tag, *_id_args)).fetchall()
    except Exception as e:
        log.warning(f"queue_starve: broadcast probe unavailable, fail-open "
                    f"(schema missing broadcast_enabled?) tag={tag}: {e}")
        try:
            _rows_on = cursor.execute(
                f"SELECT DISTINCT {_sel_cols} {_from_sql}", (tag, *_id_args)).fetchall()
        except Exception as e2:
            log.warning(f"queue_starve: capability probe failed for tag={tag}: {e2}")
            return CandidateProbe(pool_tag=tag, repo_key=repo_key or "", total_runtimes=total)
        _rows_off = []
    _cap_rows = [r for r in (_rows_on or []) if r and r[0] is not None]
    _off_rows = [r for r in (_rows_off or []) if r and r[0] is not None]
    if not _cap_rows and not _off_rows:
        return CandidateProbe(pool_tag=tag, repo_key=repo_key or "", total_runtimes=total,
                              reason_code=REASON_NO_TAG_CAPABILITY)
    _uid_cache: dict = {}

    def _uid_of(owner_name: str) -> int | str:
        if owner_name in _uid_cache:
            return _uid_cache[owner_name]
        _v: int | str = 0
        try:
            from src.domains.mgmt import public as _mgmt_public
            _v = norm_uid(_mgmt_public.account_id_by_username_valid_any(
                owner_name, cursor=cursor))
        except Exception as e:
            log.debug(f"queue_starve: user scope resolve failed for {owner_name}: {e}")
            _v = 0
        _uid_cache[owner_name] = _v
        return _v

    _tag_ids = {int(r[0]) for r in _cap_rows} | {int(r[0]) for r in _off_rows}

    _repo_keys_cache: dict = {} if repo_keys_cache is None else repo_keys_cache

    def _repo_keys_of(cred_id: int) -> set:
        if cred_id in _repo_keys_cache:
            return _repo_keys_cache[cred_id]
        _ks: set = set()
        try:
            from src.domains.runtime.public import credential_repo_set as _crs
            _ks = _crs(int(cred_id))
        except DB_ERRORS as _rke:
            log.error(f"queue_starve: repo set resolve failed cred={cred_id}: {_rke}")
        _repo_keys_cache[cred_id] = _ks
        return _ks

    _on_covering = [
        r for r in _cap_rows
        if _scope_covers(r[1], r[2], r[3], repo_key or "", user_id or 0, _uid_of,
                         explicit_set=bool(_ids),
                         cred_id=(int(r[4]) if len(r) > 4 and r[4] else None),
                         repo_keys_resolver=_repo_keys_of)]
    _off_covering = [
        r for r in _off_rows
        if _scope_covers(r[1], r[2], r[3], repo_key or "", user_id or 0, _uid_of,
                         explicit_set=bool(_ids),
                         cred_id=(int(r[4]) if len(r) > 4 and r[4] else None),
                         repo_keys_resolver=_repo_keys_of)]
    covering = len(_on_covering)
    broadcast_off = len(_off_covering)
    _reason = ""

    def _any_free_slot(rows: list) -> bool:
        try:
            from src.domains.runtime.engine.service import _engines_free_slot_map as _slot_map
            _ids = [int(r[0]) for r in rows]
            if capacity_cache is None:
                facts = _slot_map(cursor, _ids)
            else:
                missing = [eid for eid in _ids if eid not in capacity_cache]
                if missing:
                    fetched = _slot_map(cursor, missing)
                    if fetched:
                        for eid in missing:
                            capacity_cache[eid] = fetched.get(eid, True)
                facts = capacity_cache
            return any(facts.get(eid, True) for eid in _ids)
        except Exception as _ce:
            log.debug(f"queue_starve: capacity probe fail-open tag={tag}: {_ce}")
            return True

    if covering:
        if not _any_free_slot(_on_covering):
            _reason = REASON_ALL_BUSY
    elif broadcast_off:
        _reason = REASON_BROADCAST_DISABLED if _any_free_slot(_off_covering) else REASON_ALL_BUSY
    else:
        _reason = REASON_NO_SCOPE_COVERAGE
    return CandidateProbe(
        pool_tag=tag, repo_key=repo_key or "", total_runtimes=total,
        tag_engines=len(_tag_ids), scope_engines=covering,
        broadcast_off_engines=broadcast_off, reason_code=_reason,
    )


def _detail_kv(probe: CandidateProbe, waited_seconds: float, reason_code: str = "") -> str:
    return (f"repo_key={probe.repo_key or '-'} pool_tag={probe.pool_tag or '-'} "
            f"candidate_count={probe.scope_engines} tag_engines={probe.tag_engines} "
            f"broadcast_off_engines={probe.broadcast_off_engines} "
            f"waited_seconds={int(max(0.0, float(waited_seconds or 0.0)))} "
            f"reason_code={reason_code or probe.reason_code or '-'}")


def reason_text(probe: CandidateProbe, waited_seconds: float = 0.0,
                reason_code: str = "") -> str:
    _code = reason_code or probe.reason_code
    if _code == REASON_NO_TAG_CAPABILITY:
        human = (f"派发前置校验失败：全库 {probe.total_runtimes} 个已注册引擎中，"
                 f"没有任何一个启用中的引擎具备标签 {probe.pool_tag}（也无 'all' 通配引擎）——"
                 f"该池在数学上无候选，任务停止派发。请补齐该标签的引擎能力，或调整场景节点。")
    elif _code == REASON_NO_SCOPE_COVERAGE:
        human = (f"派发前置校验失败：具备标签 {probe.pool_tag} 的 {probe.tag_engines} 个引擎中，"
                 f"没有一条的 scope/owner 覆盖本任务仓库 {probe.repo_key or '-'}——"
                 f"该池对本仓库无候选，任务停止派发。请把引擎 scope 配置为 global，"
                 f"或绑定覆盖该仓库的引擎。")
    elif _code == REASON_BROADCAST_DISABLED:
        human = (f"派发前置校验失败：具备标签 {probe.pool_tag} 且 scope 覆盖本任务仓库 "
                 f"{probe.repo_key or '-'} 的 {probe.broadcast_off_engines} 台引擎均已关闭广播"
                 f"（broadcast_enabled=0），不再作为广播候选；这些引擎若在显式集合内仍可认领，"
                 f"但任务未被认领——请打开这些引擎的广播开关，或改绑参与广播的引擎。")
    else:
        human = "派发前置校验失败：池内无可认领引擎，任务停止派发。"
    return f"{human}（{_detail_kv(probe, waited_seconds, _code)}，Issue #4443）"


def timeout_text(probe: CandidateProbe, waited_seconds: float, cancel_seconds: int) -> str:
    _waited = int(max(0.0, float(waited_seconds or 0.0)))
    _cancel = int(cancel_seconds)
    if probe.reason_code == REASON_BROADCAST_DISABLED:
        human = (f"排队 {_waited}s 超过硬阈值 {_cancel}s 仍无引擎认领，任务已自动取消："
                 f"具备标签 {probe.pool_tag} 且 scope 覆盖本任务仓库 {probe.repo_key or '-'} 的 "
                 f"{probe.broadcast_off_engines} 台引擎均已关闭广播（broadcast_enabled=0），"
                 f"不再作为广播候选；这些引擎若在显式集合内仍可认领，但任务未被认领——"
                 f"请打开这些引擎的广播开关，或改绑参与广播的引擎。")
    elif probe.reason_code == REASON_ALL_BUSY:
        _cand = max(probe.scope_engines, probe.broadcast_off_engines)
        human = (f"排队 {_waited}s 超过硬阈值 {_cancel}s 仍无引擎认领，任务已自动取消："
                 f"具备标签 {probe.pool_tag} 且 scope 覆盖本任务仓库 {probe.repo_key or '-'} 的 "
                 f"{_cand} 台候选引擎均已满载（all_busy）——"
                 f"请提高 max_concurrent 或新增引擎。")
    else:
        human = (f"排队 {_waited}s 超过硬阈值 {_cancel}s "
                 f"仍无引擎认领，任务已自动取消：池内存在 scope 覆盖的引擎（{probe.scope_engines} 台），"
                 f"但都没有认领——请检查引擎在线/满载/健康分与后端冷却状态。")
    _code = (probe.reason_code
             if probe.reason_code in (REASON_BROADCAST_DISABLED, REASON_ALL_BUSY)
             else REASON_WAIT_TIMEOUT)
    return f"{human}（{_detail_kv(probe, waited_seconds, _code)}，Issue #4443）"


def should_gate(*, runtime_id: int, pool_tag: str = "", pool_agent_type: str = "") -> bool:
    if not gate_enabled():
        return False
    if int(runtime_id or 0) != 0:
        return False
    return bool((pool_tag or pool_agent_type or "").strip())


def apply_structural_gate(cursor, *, task_id: str, probe: CandidateProbe,
                          waited_seconds: float = 0.0, commit=None) -> bool:
    if not probe.structural or not task_id:
        return False
    return converge_queued_task(
        cursor, task_id=task_id, final_status="failed",
        text=reason_text(probe, waited_seconds=waited_seconds),
        log_scope="queue_starved_gate",
        diag=f"queue_starved_{probe.reason_code}={_now_iso()}",
        commit=commit,
    )


_MAX_ERRORS_TEXT = 8000
_MAX_DIAG_NOTE = 2000


def _bounded_json_list(items: list) -> str:
    while items:
        _out = json.dumps(items, ensure_ascii=False)
        if len(_out) <= _MAX_ERRORS_TEXT:
            return _out
        items.pop(0)
    return "[]"


def _append_diag(errors_text: str, diag: str) -> str:
    if not diag:
        return errors_text or ""
    _raw = errors_text or ""
    if not _raw.strip():
        return json.dumps([{"diagnostic": True, "note": str(diag)[:_MAX_DIAG_NOTE]}],
                          ensure_ascii=False)[:_MAX_ERRORS_TEXT]
    try:
        _parsed = json.loads(_raw)
    except Exception:
        _parsed = None
    if isinstance(_parsed, list):
        _parsed.append({"diagnostic": True, "note": str(diag)[:_MAX_DIAG_NOTE]})
        _out = _bounded_json_list(_parsed)
        if _out != "[]":
            return _out
        return json.dumps([{"diagnostic": True, "note": str(diag)[:_MAX_DIAG_NOTE]}],
                          ensure_ascii=False)
    _diag = str(diag)[:_MAX_DIAG_NOTE]
    return f"{_raw}\n{_diag}"[-_MAX_ERRORS_TEXT:]


def append_diag(errors_text: str, diag: str) -> str:
    return _append_diag(errors_text, diag)


def converge_queued_task(cursor, *, task_id: str, final_status: str, text: str,
                         log_scope: str, diag: str = "", error_code: str = "",
                         commit=None) -> bool:
    _now = _now_iso()
    try:
        _row = cursor.execute("SELECT errors, event_seq FROM agent_tasks WHERE id=?",
                              (task_id,)).fetchone()
    except Exception:
        _row = None
    _errors = (_row[0] or "") if _row else ""
    _event_seq = _row[1] if _row else 0
    _new_errors = _append_diag(_errors, diag)
    if error_code:
        try:
            _parsed_err = json.loads(_new_errors)
            if isinstance(_parsed_err, list):
                _parsed_err.append({
                    "error_code": str(error_code),
                    "task_id": str(task_id),
                    "reason": str(text or "")[:500],
                })
                _new_errors = _bounded_json_list(_parsed_err)
        except Exception as e:
            log.debug(f"queue_starve: errors json parse failed task={task_id}: {e}")
    _exit_code = -1 if final_status == "cancelled" else 1
    try:
        cursor.execute(
            "UPDATE agent_tasks SET status=?, result_text=?, errors=?, exit_code=?, "
            "completed_at=?, stream_ended=1 WHERE id=? AND status='queued'",
            (final_status, text, _new_errors, _exit_code, _now, task_id))
        if cursor.rowcount <= 0:
            return False
        log.warning(f"{log_scope}: task {task_id} -> {final_status}: {text}")
        if _event_seq:
            try:
                from src.domains.runtime.engine.service import _cascade_event_terminal
                _cascade_event_terminal(
                    cursor, _event_seq, final_status, exit_code=_exit_code,
                    task_status=final_status, task_result_text=text, task_id=task_id)
            except Exception as _ce:
                log.warning(f"{log_scope}: cascade event {_event_seq} for task "
                            f"{task_id} failed: {_ce}")
        _commit_cursor_scope(cursor, commit)
        return True
    except Exception as e:
        log.warning(f"{log_scope}: converge task {task_id} failed: {e}")
        return False


def mark_warned(cursor, *, task_id: str, commit=None) -> bool:
    try:
        _row = cursor.execute("SELECT errors FROM agent_tasks WHERE id=? AND status='queued'",
                              (task_id,)).fetchone()
    except Exception as e:
        log.debug(f"queue_starve: warn marker read failed for {task_id}: {e}")
        return False
    if not _row:
        return False
    _errors = _row[0] or ""
    if already_warned(_errors):
        return False
    _marker = f"{_WARN_MARKER}{_now_iso()}"
    _new = _append_diag(_errors, _marker)
    try:
        cursor.execute("UPDATE agent_tasks SET errors=? WHERE id=? AND status='queued'",
                       (_new[:_MAX_ERRORS_TEXT], task_id))
        if cursor.rowcount <= 0:
            return False
        _commit_cursor_scope(cursor, commit)
        return True
    except Exception as e:
        log.warning(f"queue_starve: warn marker write failed for {task_id}: {e}")
        return False


def _commit_cursor_scope(cursor, commit=None) -> None:
    try:
        if commit is not None:
            commit()
            return
        _conn = getattr(cursor, "connection", None)
        if _conn is not None:
            _conn.commit()
            return
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            db.commit()
    except Exception as e:
        log.debug(f"queue_starve commit failed: {e}")


def already_warned(errors_text: str) -> bool:
    return _WARN_MARKER in (errors_text or "")


def _record_starved_metric(pool_tag: str, repo_key: str, reason_code: str = "") -> None:
    try:
        from src.domains.insight import observability as _obs
        _obs.record_task_queue_starved(pool_tag, repo_key)
        if reason_code == REASON_NO_TAG_CAPABILITY:
            _obs.record_task_pool_tag_empty(pool_tag, repo_key, "tag_map_empty")
    except Exception as e:
        log.debug(f"queue_starve: metric record skipped: {e}")


@contextlib.contextmanager
def _default_cursor_factory():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        yield db.cursor()


def _age_seconds(created_at, now: float) -> float | None:
    if not created_at:
        return None
    try:
        dt = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0.0, now - dt.timestamp())


def sweep_queue_starved_once(*, cursor_factory=None, commit=None,
                             warn_seconds: int | None = None,
                             cancel_seconds: int | None = None,
                             min_age_seconds: int | None = None,
                             task_ids: list[str] | None = None,
                             now: float | None = None) -> int:
    if not sweep_enabled():
        return 0
    _warn, _cancel, _min_age = thresholds()
    _warn = _warn if warn_seconds is None else int(warn_seconds)
    _cancel = _cancel if cancel_seconds is None else int(cancel_seconds)
    _min_age = _min_age if min_age_seconds is None else int(min_age_seconds)
    if _cancel < _warn:
        _cancel = _warn
    _now = time.time() if now is None else float(now)
    factory = cursor_factory or _default_cursor_factory
    _ids = [str(i) for i in (task_ids or []) if str(i or "").strip()]
    converged = 0
    try:
        with factory() as c:
            _sql = ("SELECT id, pool_tag, pool_agent_type, repo_key, user_id, created_at, errors, "
                    "pool_engine_ids, pool_engine_uids FROM agent_tasks "
                    "WHERE status='queued' AND runtime_id=0")
            _params: tuple = ()
            if _ids:
                _sql += f" AND id IN ({','.join('?' * len(_ids))})"
                _params = tuple(_ids)
            try:
                rows = c.execute(_sql, _params).fetchall()
            except Exception as e:
                log.warning(f"queue_starve: queued task scan failed: {e}")
                return 0
            _capacity_cache: dict = {}
            _repo_keys_cache: dict = {}
            def _load_list(_raw) -> list:
                try:
                    _v = json.loads(_raw) if _raw else []
                except Exception:
                    return []
                return _v if isinstance(_v, list) else []

            _uid_to_rid: dict[str, int] = {}
            _uid_resolve_failed = False
            _all_uids = sorted({str(_u) for _row in (rows or [])
                                for _u in _load_list(_row[8]) if str(_u or "").strip()})
            for _start in range(0, len(_all_uids), SQL_IN_TERMS):
                _chunk = _all_uids[_start:_start + SQL_IN_TERMS]
                try:
                    _uid_rows = c.execute(
                        "SELECT engine_uid, id FROM agent_runtimes WHERE engine_uid IN "
                        f"({','.join('?' * len(_chunk))})", tuple(_chunk)).fetchall()
                    for _u, _rid in _uid_rows or []:
                        if _rid is not None:
                            _uid_to_rid[str(_u)] = int(_rid)
                except Exception as _ue:
                    _uid_resolve_failed = True
                    log.warning(f"queue_starve: engine uid resolve failed: {_ue}")
            for (tid, pool_tag, pool_agent_type, repo_key, uid, created_at, errors,
                 _peids, _puids) in (rows or []):
                _tag = (pool_tag or pool_agent_type or "").strip()
                if _uid_resolve_failed and _load_list(_puids):
                    continue
                _engine_ids = _load_list(_peids) + [
                    _uid_to_rid[str(_u)] for _u in _load_list(_puids)
                    if str(_u) in _uid_to_rid]
                try:
                    age = _age_seconds(created_at, _now)
                    if age is None or age < _min_age:
                        continue
                    if not _tag:
                        continue
                    probe = probe_claim_candidates(
                        c, pool_tag=_tag, repo_key=repo_key or "", user_id=uid or 0,
                        engine_ids=_engine_ids, capacity_cache=_capacity_cache,
                        repo_keys_cache=_repo_keys_cache)
                    if probe.structural:
                        if apply_structural_gate(c, task_id=tid, probe=probe,
                                                 waited_seconds=age, commit=commit):
                            converged += 1
                            _record_starved_metric(probe.pool_tag, probe.repo_key,
                                                   probe.reason_code)
                        continue
                    if age >= _cancel:
                        _cancel_code = (probe.reason_code
                                        if probe.reason_code in (
                                            REASON_BROADCAST_DISABLED, REASON_ALL_BUSY)
                                        else REASON_WAIT_TIMEOUT)
                        if converge_queued_task(
                                c, task_id=tid, final_status="cancelled",
                                text=timeout_text(probe, age, _cancel),
                                log_scope="queue_starved_sweep",
                                diag=f"queue_starved_{_cancel_code}={_now_iso()}",
                                error_code=_cancel_code,
                                commit=commit):
                            converged += 1
                            _record_starved_metric(_tag, repo_key or "")
                        continue
                    if age >= _warn and not already_warned(errors or ""):
                        if mark_warned(c, task_id=tid, commit=commit):
                            log.warning(
                                f"queue_starved: repo_key={repo_key or '-'} pool_tag={_tag} "
                                f"waited_seconds={int(age)} threshold_seconds={_warn} "
                                f"candidate_count={probe.scope_engines} "
                                f"reason_code={REASON_WAIT_WARN} task={tid}（Issue #4443）")
                            _record_starved_metric(_tag, repo_key or "")
                except Exception as e:
                    log.warning(
                        f"queue_starve: sweep task skipped task={tid} "
                        f"repo_key={repo_key or '-'} pool_tag={_tag or '-'} "
                        f"error_type={type(e).__name__} error={e}")
                    continue
    except Exception as e:
        log.warning(f"queue_starve: sweep failed: {e}")
    return converged
