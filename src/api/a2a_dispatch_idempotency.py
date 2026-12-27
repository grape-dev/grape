from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone

from src.kernel.config import log
from src.api.pipeline_constants import (
    HANDOFF_RESULT_PENDING_REVIEW,
    NO_CODE_CHANGE_RE,
)

_A2A_FINGERPRINT_ANCHOR = "_grape_runtime_a2a_dispatch_fingerprint_total"


def _obs_counter(anchor: str, name: str, doc: str, labels=None):
    from src.domains.insight import public as _obs_public
    _reg = _obs_public.prometheus_registry()
    _existing = getattr(_reg, anchor, None)
    if _existing is not None:
        return _existing
    from prometheus_client import Counter
    _counter = Counter(name, doc, labels or [], registry=_reg)
    try:
        setattr(_reg, anchor, _counter)
    except Exception as _anchor_e:
        pass
    return _counter


_a2a_fingerprint_total = None
try:
    _a2a_fingerprint_total = _obs_counter(
        _A2A_FINGERPRINT_ANCHOR,
        "grape_runtime_a2a_dispatch_fingerprint_total",
        "a2a dispatch fingerprint idempotency ledger outcomes (issue #4909)",
        ["operation", "outcome"])
except Exception as _e:
    _a2a_fingerprint_total = None
    log.warning(f"a2a fingerprint counter unavailable: {type(_e).__name__}: {_e}")


def _metrics_fingerprint_inc(operation: str, outcome: str) -> None:
    if _a2a_fingerprint_total is not None:
        try:
            _a2a_fingerprint_total.labels(operation=operation, outcome=outcome).inc()
        except Exception:
            log.warning("a2a fingerprint metric bump failed")


__all__ = [
    "A2A_FINGERPRINT_WINDOW_SECONDS",
    "A2A_FINGERPRINT_DUPLICATE_REASON",
    "A2A_ACTIVE_FINGERPRINT_STATUSES",
    "COMMENT_DISPATCH_NAMESPACE",
    "COMMENT_DISPATCH_DUPLICATE_REASON",
    "resolve_comment_dispatch_scope",
    "compute_comment_dispatch_fingerprint",
    "claim_comment_dispatch_fingerprint",
    "bind_comment_dispatch_fingerprint",
    "release_comment_dispatch_fingerprint",
    "record_comment_dispatch_skip",
    "A2A_ISSUE_CLOSED_REASON",
    "A2A_ISSUE_CLOSED_PREMATURELY_REASON",
    "A2A_ISSUE_CLOSED_PENDING_REVIEW_REASON",
    "record_pending_review_fallback",
    "A2A_TASK_CANCELLED_REASON",
    "A2A_TASK_FAILED_REASON",
    "A2A_ISSUE_CLOSED_ERROR_CODE",
    "A2A_TASK_CANCELLED_ERROR_CODE",
    "A2A_TASK_FAILED_ERROR_CODE",
    "A2A_ISSUE_TERMINAL_IGNORABLE_ERROR_CODE",
    "canonical_payload",
    "trigger_comment_id",
    "compute_dispatch_fingerprint",
    "fingerprint_window_seconds",
    "find_fingerprint_duplicate",
    "claim_dispatch_fingerprint",
    "bind_dispatch_fingerprint",
    "release_dispatch_fingerprint",
    "record_fingerprint_skip",
    "record_issue_closed_skip",
    "record_dispatch_block_skip",
    # Issue #7521: closed-prematurely Issue rework dispatch bypass audit.
    "A2A_PR_REWORK_BYPASS_REASON",
    "record_closed_prematurely_pr_rework_allow",
    "is_issue_closed_state",
    "CLOSED_ISSUE_STATES",
    "check_issue_closed",
    "check_issue_lifecycle",
    "check_issue_state_consistency",
    "A2A_SOURCE_DUPLICATE_REASON",
    "compute_source_dispatch_key",
    "claim_source_dispatch",
    "record_same_source_skip",
    "A2A_ISSUE_STATUS_DRIFT_REASON",
    "ISSUE_TASK_BLOCK_CODES",
    "A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY",
    "A2A_FOLLOWUP_CONTEXT_MARKERS",
    "detect_followup_semantics",
    "has_followup_semantics",
    "should_allow_closed_dispatch",
    "closed_issue_alternatives",
    "A2A_REVIEW_AGENTS",
    "A2A_PR_REWORK_AGENTS",
    "check_associated_pr_reviewable",
    "A2A_COMMENT_ONLY_RECTIFICATION_MARKERS",
    "A2A_RECTIFICATION_ONLY_QUALIFIERS",
    "A2A_RECTIFICATION_SEMANTICS",
    "A2A_NO_CODE_CHANGE_RE",
    "detect_comment_only_rectification",
]

from src.kernel.repo_key import (
    A2A_ISSUE_CLOSED as A2A_ISSUE_CLOSED_ERROR_CODE,
    A2A_ISSUE_TERMINAL_IGNORABLE as A2A_ISSUE_TERMINAL_IGNORABLE_ERROR_CODE,
    A2A_TASK_CANCELLED as A2A_TASK_CANCELLED_ERROR_CODE,
    A2A_TASK_FAILED as A2A_TASK_FAILED_ERROR_CODE,
)

A2A_FINGERPRINT_WINDOW_SECONDS = 1800
A2A_FINGERPRINT_DUPLICATE_REASON = "duplicate_fingerprint"
A2A_ISSUE_CLOSED_REASON = "issue_closed"
A2A_ISSUE_CLOSED_PREMATURELY_REASON = "issue_closed_prematurely"
# Issue #7521：关联 PR 仍 open 时放行提前关闭 Issue 的返工派发，响应/审计的 bypass 归因。
A2A_PR_REWORK_BYPASS_REASON = "issue_closed_prematurely_pr_open"
# Issue #6386：目标 PR 已合入、关联 Issue 已关闭时的派发回落留证码。与真实拒绝
# （issue_closed）分开落 event_skipped，供巡检/消费方区分「未建任务但未静默丢失」。
A2A_ISSUE_CLOSED_PENDING_REVIEW_REASON = "issue_closed_pending_review"
A2A_TASK_CANCELLED_REASON = "task_cancelled"
A2A_TASK_FAILED_REASON = "task_failed"
A2A_ISSUE_STATUS_DRIFT_REASON = "issue_status_drift"
ISSUE_TASK_BLOCK_CODES = (
    A2A_TASK_CANCELLED_REASON,
    A2A_TASK_FAILED_REASON,
    A2A_ISSUE_CLOSED_REASON,
)

_VOLATILE_KEYS = frozenset({
    "source_seq", "source_event_seq", "ref_seq", "event_seq", "seq",
    "exclude_event_seq", "timestamp", "ts", "time", "created_at", "updated_at",
    "started_at", "completed_at", "request_id", "req_id", "trace_id", "span_id",
    "delivery_id", "attempt", "retry_count",
    "idempotency_key", "fingerprint", "dispatch_fingerprint",
    "force", "queue", "allow_queue", "run_id", "generation", "nonce",
    "_a2a_queue", "_not_before", "_reissue", "_reissue_from",
})

_HIT_STATUSES = ("pending", "queued", "dispatched", "running", "completed")
A2A_ACTIVE_FINGERPRINT_STATUSES = ("pending", "queued", "dispatched", "running")

A2A_FINGERPRINT_TABLE = "grape_t_a2a_dispatch_fingerprint"

from src.domains.runtime.migrations.a2a_dispatch_fingerprint import (
    DDL as _TABLE_DDL)
assert _TABLE_DDL.split()[5] == A2A_FINGERPRINT_TABLE, "fingerprint DDL drift"

_table_ready = False


def _rt_pair():
    from src.kernel.owner_db import db_pair
    return db_pair("runtime")


def _ensure_table() -> None:
    global _table_ready
    if _table_ready:
        return
    try:
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(_TABLE_DDL)
            db.commit()
        _table_ready = True
    except Exception as exc:
        log.warning(f"a2a fingerprint: ensure ledger table failed (degrade to event scan): {exc}")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_ts(value):
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(
            tzinfo=timezone.utc)
    raw = str(value or "").strip()
    if not raw:
        return None
    from src.kernel.time_utils import normalize_event_time
    try:
        dt = datetime.fromisoformat(str(normalize_event_time(raw)).replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fingerprint_window_seconds() -> int:
    raw = str(os.environ.get("A2A_FINGERPRINT_WINDOW_SECONDS") or "").strip()
    if not raw:
        return A2A_FINGERPRINT_WINDOW_SECONDS
    try:
        val = int(raw)
    except ValueError:
        log.warning(f"invalid A2A_FINGERPRINT_WINDOW_SECONDS {raw!r}, fallback to "
                    f"{A2A_FINGERPRINT_WINDOW_SECONDS}")
        return A2A_FINGERPRINT_WINDOW_SECONDS
    if val < 1:
        log.warning("A2A_FINGERPRINT_WINDOW_SECONDS below 1, clamped to 1")
        return 1
    if val > 3600:
        log.warning("A2A_FINGERPRINT_WINDOW_SECONDS above 3600, clamped to 3600")
        return 3600
    return val


def _canon(value):
    if isinstance(value, dict):
        out = {}
        for k, v in sorted(value.items(), key=lambda kv: str(kv[0])):
            key_s = str(k)
            if key_s in _VOLATILE_KEYS:
                continue
            if key_s == "attachments" and isinstance(v, (list, tuple)):
                from src.kernel.time_utils import canonical_attachments
                out[key_s] = canonical_attachments(v)
            else:
                out[key_s] = _canon(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_canon(v) for v in value]
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    return value


def canonical_payload(payload) -> str:
    if not isinstance(payload, dict):
        payload = {}
    return json.dumps(_canon(payload), ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


_TRIGGER_COMMENT_KEYS = (
    "trigger_comment_id", "comment_id", "source_comment_id", "note_id",
)


def trigger_comment_id(payload) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in _TRIGGER_COMMENT_KEYS:
        _v = payload.get(key)
        if _v not in (None, ""):
            return str(_v).strip()
    for nest in ("object_attributes", "comment", "note"):
        _obj = payload.get(nest)
        if isinstance(_obj, dict):
            for key in ("id", "noteable_id", "comment_id"):
                _v = _obj.get(key)
                if _v not in (None, ""):
                    return str(_v).strip()
    return ""


def compute_dispatch_fingerprint(repository, issue_number, agent, payload) -> str:
    repo = str(repository or "").strip().lower()
    num = str(issue_number or "").strip().lstrip("#")
    role = str(agent or "").strip().lower()
    _cid = trigger_comment_id(payload)
    _cid_part = f"|c:{_cid}" if _cid else ""
    raw = f"{repo}|{num}|{role}{_cid_part}|{canonical_payload(payload)}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    return "a2afp:" + digest


def _issue_num(issue_number) -> str:
    return str(issue_number or "").strip().lstrip("#")


COMMENT_DISPATCH_NAMESPACE = "cmtdisp"
COMMENT_DISPATCH_DUPLICATE_REASON = "duplicate_comment_dispatch"


def resolve_comment_dispatch_scope(comment_id, body="") -> str:
    cid = str(comment_id or "").strip()
    if cid:
        return "cid:" + cid
    digest = hashlib.sha256(str(body or "").encode("utf-8")).hexdigest()
    return "body-sha256:" + digest


def compute_comment_dispatch_fingerprint(repository, issue_number, comment_id,
                                         agent, body="") -> str:
    repo = str(repository or "").strip().lower()
    num = _issue_num(issue_number)
    role = str(agent or "").strip().lower()
    scope = resolve_comment_dispatch_scope(comment_id, body)
    raw = f"{repo}|{num}|{role}|{scope}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    return COMMENT_DISPATCH_NAMESPACE + ":" + digest


def claim_comment_dispatch_fingerprint(repo_key: str, issue_number, agent: str,
                                       fingerprint: str,
                                       window_seconds: int | None = None) -> tuple:
    return claim_dispatch_fingerprint(repo_key, issue_number, agent, fingerprint,
                                      window_seconds)


def bind_comment_dispatch_fingerprint(repo_key: str, fingerprint: str, event_seq: int,
                                      status: str = "running") -> bool:
    return bind_dispatch_fingerprint(repo_key, fingerprint, event_seq, status)


def release_comment_dispatch_fingerprint(repo_key: str, fingerprint: str) -> None:
    release_dispatch_fingerprint(repo_key, fingerprint)


def record_comment_dispatch_skip(repo_key: str, issue_number, agent: str,
                                 fingerprint: str, info: dict,
                                 comment_id="", body_sha256="",
                                 event_type="issue_comment") -> str:
    _seq = int((info or {}).get("seq") or 0)
    detail = (f"target={agent} comment_id={comment_id or ''} "
              f"body_sha256={body_sha256 or ''} fingerprint={fingerprint} "
              f"existing_seq={_seq} status={(info or {}).get('status', '')}")
    try:
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(
            repo_key, event_type or "issue_comment",
            COMMENT_DISPATCH_DUPLICATE_REASON, detail,
            issue_id=f"#{_issue_num(issue_number)}" if issue_number else "")
    except Exception as exc:
        log.warning(f"comment dispatch fingerprint: record skip failed: {exc}")
    return detail



def find_fingerprint_duplicate(repo_key: str, issue_number, agent: str,
                               fingerprint: str, window_seconds: int | None = None,
                               exclude_seq: int = 0, statuses=None) -> dict:
    out = _find_fingerprint_duplicate_impl(repo_key, issue_number, agent,
                                           fingerprint, window_seconds,
                                           exclude_seq, statuses)
    _metrics_fingerprint_inc("find", "hit" if out else "miss")
    return out


def _find_fingerprint_duplicate_impl(repo_key: str, issue_number, agent: str,
                                     fingerprint: str, window_seconds: int | None = None,
                                     exclude_seq: int = 0, statuses=None) -> dict:
    if not (repo_key and fingerprint):
        return {}
    window = fingerprint_window_seconds() if window_seconds is None else int(window_seconds)
    if window <= 0:
        return {}
    cutoff = datetime.now(timezone.utc).replace(microsecond=0)
    from datetime import timedelta
    cutoff = cutoff - timedelta(seconds=window)
    num = _issue_num(issue_number)
    compact = f'%"dispatch_fingerprint":"{fingerprint}"%'
    spaced = f'%"dispatch_fingerprint": "{fingerprint}"%'
    try:
        from src.domains.runtime.event_store import db as _es_db, db_lock as _es_lock
        with _es_lock:
            c = _es_db.cursor()
            c.execute(
                "SELECT seq, status, created_at, payload FROM events "
                "WHERE repo_key=? AND issue_id IN (?, ?) AND event_type='a2a_event' "
                "AND (payload LIKE ? OR payload LIKE ?) ORDER BY seq DESC LIMIT 200",
                (repo_key, f"#{num}", num, compact, spaced))
            rows = c.fetchall() or []
    except Exception as exc:
        log.warning(f"a2a fingerprint: event scan failed (allow-through): {exc}")
        return {}
    _allowed = tuple(statuses) if statuses else _HIT_STATUSES
    for seq, status, created_at, payload_raw in rows:
        if exclude_seq and int(seq or 0) == int(exclude_seq):
            continue
        if str(status or "").strip() not in _allowed:
            continue
        try:
            _p = json.loads(payload_raw or "{}")
        except Exception:
            _p = {}
        if not isinstance(_p, dict):
            continue
        if str(_p.get("dispatch_fingerprint") or "") != fingerprint:
            continue
        dt = _parse_ts(created_at)
        if dt is None or dt < cutoff:
            continue
        return {"seq": int(seq or 0), "status": str(status or ""),
                "created_at": created_at, "fingerprint": fingerprint,
                "dup_of": int(seq or 0), "handoff_seq": int(seq or 0),
                "dedup_reason": "fingerprint"}
    return {}



def _row_id(repo_key: str, fingerprint: str) -> str:
    return hashlib.sha256(f"{repo_key}|{fingerprint}".encode("utf-8")).hexdigest()[:32]


def claim_dispatch_fingerprint(repo_key: str, issue_number, agent: str,
                               fingerprint: str, window_seconds: int | None = None,
                               bind_event_seq: int = 0,
                               claim_timeout_seconds: int | None = None) -> tuple:
    """尝试占位 fingerprint（A13：结果单点埋点）。

    返回 ``("claimed", 0)`` 表示本路派发获得执行权；
    ``("duplicate", {"seq": N, "status": "...", "fingerprint": ...})`` 表示窗口内
    已有派发（同键并发只有一路成功）；``("degraded", 0)`` 表台账不可用时放行。

    ``bind_event_seq`` 非 0 时把「校验 + 绑定 running」合并进同一台账事务：
    首次 INSERT 直接用该 seq 落 ``event_seq``/``status=running``，窗口过期或失败
    回收的 UPDATE 也一次性绑定该 seq，避免 claim 与 bind 分属两次事务期间崩溃
    残留 ``event_seq=0`` 空占位阻塞后续合法重派（Issue #6227 复审）。

    ``claim_timeout_seconds`` 非空时，未绑定事件（``event_seq=0``）的占位在超过
    该时长后允许原子回收——覆盖「claim 后、事件落库前进程中断」留下的空占位
    （Issue #7007 生命周期锚：TTL 是月度窗口，不能让一次崩溃阻塞整段 TTL）。
    """
    out = _claim_dispatch_fingerprint_impl(repo_key, issue_number, agent,
                                           fingerprint, window_seconds,
                                           bind_event_seq=bind_event_seq,
                                           claim_timeout_seconds=claim_timeout_seconds)
    _metrics_fingerprint_inc("claim", str(out[0] or "unknown"))
    return out


def _claim_dispatch_fingerprint_impl(repo_key: str, issue_number, agent: str,
                                     fingerprint: str, window_seconds: int | None = None,
                                     bind_event_seq: int = 0,
                                     claim_timeout_seconds: int | None = None,
                                     hit_statuses=None) -> tuple:
    if not (repo_key and fingerprint):
        return "claimed", 0
    _hit_statuses = tuple(hit_statuses) if hit_statuses else _HIT_STATUSES
    window = fingerprint_window_seconds() if window_seconds is None else int(window_seconds)
    _ensure_table()
    now = _now_iso()
    cutoff = datetime.now(timezone.utc).replace(microsecond=0)
    from datetime import timedelta
    cutoff_s = (cutoff - timedelta(seconds=max(window, 1))).isoformat()
    _claim_cutoff_s = ""
    _claim_timeout = int(claim_timeout_seconds or 0)
    if _claim_timeout > 0:
        _claim_cutoff_s = (cutoff - timedelta(seconds=_claim_timeout)).isoformat()
    num = _issue_num(issue_number)
    _row = _row_id(repo_key, fingerprint)
    try:
        _bind_seq = int(bind_event_seq or 0)
    except (TypeError, ValueError):
        _bind_seq = 0
    _init_event_seq = _bind_seq if _bind_seq > 0 else 0
    _init_status = "running" if _bind_seq > 0 else "claimed"
    try:
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            try:
                c.execute(
                    "INSERT INTO grape_t_a2a_dispatch_fingerprint "
                    "(id, repo_key, fingerprint, issue_id, agent_type, event_seq, status, "
                    "window_seconds, first_seen_at, last_seen_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (_row, repo_key, fingerprint, f"#{num}", str(agent or ""),
                     _init_event_seq, _init_status, window, now, now))
                db.commit()
                return "claimed", 0
            except Exception:
                try:
                    db.rollback()
                except Exception:
                    pass
            # 2) 已有行：窗口过期 / 空占位超时则条件 UPDATE 抢占（原子，只有一路
            # rowcount=1）。空占位（event_seq=0）用 claim 超时单独判定，避免 TTL
            # 窗口内一次「claim 后崩溃」阻塞整段窗口（Issue #7007）。
            _reclaim_where = "first_seen_at < ?"
            _reclaim_params = [cutoff_s]
            if _claim_cutoff_s:
                _reclaim_where += " OR (event_seq=0 AND first_seen_at < ?)"
                _reclaim_params.append(_claim_cutoff_s)
            c.execute(
                "UPDATE grape_t_a2a_dispatch_fingerprint "
                "SET last_seen_at=?, event_seq=?, status=?, window_seconds=?, "
                "first_seen_at=? WHERE repo_key=? AND fingerprint=? AND ("
                + _reclaim_where + ")",
                (now, _init_event_seq, _init_status, window, now,
                 repo_key, fingerprint, *_reclaim_params))
            if int(getattr(c, "rowcount", 0) or 0) > 0:
                db.commit()
                return "claimed", 0
            db.commit()
            c.execute(
                "SELECT event_seq, status, first_seen_at FROM "
                "grape_t_a2a_dispatch_fingerprint WHERE repo_key=? AND fingerprint=? LIMIT 1",
                (repo_key, fingerprint))
            row = c.fetchone()
        if row:
            _seq = int(row[0] or 0)
            _status = str(row[1] or "")
            if _seq <= 0:
                return "duplicate", {"seq": _seq, "status": _status or "claimed",
                                     "fingerprint": fingerprint,
                                     "dup_of": _seq, "handoff_seq": _seq,
                                     "dedup_reason": "fingerprint"}
            _event_status = ""
            try:
                from src.domains.runtime.event_store import db as _es_db, db_lock as _es_lock
                with _es_lock:
                    _ec = _es_db.cursor()
                    _ec.execute("SELECT status FROM events WHERE seq=? AND repo_key=? LIMIT 1",
                                (_seq, repo_key))
                    _er = _ec.fetchone()
                if _er:
                    _event_status = str(_er[0] or "")
            except Exception as _ee:
                log.warning(f"a2a fingerprint: read bound event state failed seq={_seq}: {_ee}")
            if _event_status in _hit_statuses:
                db, lock = _rt_pair()
                with lock:
                    _c = db.cursor()
                    _c.execute(
                        "UPDATE grape_t_a2a_dispatch_fingerprint SET status=?, last_seen_at=? "
                        "WHERE repo_key=? AND fingerprint=?",
                        (_event_status, now, repo_key, fingerprint))
                    db.commit()
                return "duplicate", {"seq": _seq, "status": _event_status,
                                     "fingerprint": fingerprint,
                                     "dup_of": _seq, "handoff_seq": _seq,
                                     "dedup_reason": "fingerprint"}
            db, lock = _rt_pair()
            with lock:
                _c = db.cursor()
                _c.execute(
                    "UPDATE grape_t_a2a_dispatch_fingerprint "
                    "SET event_seq=?, status=?, last_seen_at=?, first_seen_at=? "
                    "WHERE repo_key=? AND fingerprint=? AND event_seq=?",
                    (_init_event_seq, _init_status, now, now, repo_key, fingerprint, _seq))
                _ok = int(getattr(_c, "rowcount", 0) or 0) > 0
                db.commit()
            if _ok:
                return "claimed", 0
            return "duplicate", {"seq": _seq, "status": _event_status or _status,
                                 "fingerprint": fingerprint,
                                 "dup_of": _seq, "handoff_seq": _seq,
                                 "dedup_reason": "fingerprint"}
        return "claimed", 0
    except Exception as exc:
        log.warning(f"a2a fingerprint: claim ledger degraded (allow-through): {exc}")
        return "degraded", 0


def bind_dispatch_fingerprint(repo_key: str, fingerprint: str, event_seq: int,
                              status: str = "running") -> bool:
    if not (repo_key and fingerprint and event_seq):
        return False
    _ensure_table()
    try:
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_t_a2a_dispatch_fingerprint SET event_seq=?, status=?, "
                "last_seen_at=? WHERE repo_key=? AND fingerprint=?",
                (int(event_seq), str(status or "running"), _now_iso(),
                 repo_key, fingerprint))
            db.commit()
        return True
    except Exception as exc:
        log.warning(f"a2a fingerprint: bind event failed seq={event_seq}: {exc}")
        return False


def upsert_dispatch_fingerprint(repo_key: str, fingerprint: str,
                                issue_number, agent: str, event_seq: int,
                                status: str = "running",
                                window_seconds: int | None = None) -> bool:
    """把台账行绑定到事件，缺失时新建（force 首派无占位行时不会命中 0 行）。

    与 ``bind_dispatch_fingerprint`` 只 UPDATE 不同：force 跳过 claim 后可能既无
    占位也无旧绑定，这里的插入保证锚始终建立；已有行则刷新 event_seq/status，
    并把 first_seen_at 推进到本次，让 TTL 从最新交棒事件起算。
    """
    if not (repo_key and fingerprint and event_seq):
        return False
    window = fingerprint_window_seconds() if window_seconds is None else int(window_seconds)
    num = _issue_num(issue_number)
    _ensure_table()
    now = _now_iso()
    try:
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()

            def _refresh_binding():
                c.execute(
                    "UPDATE grape_t_a2a_dispatch_fingerprint "
                    "SET event_seq=?, status=?, last_seen_at=?, first_seen_at=?, "
                    "window_seconds=? WHERE repo_key=? AND fingerprint=?",
                    (int(event_seq), str(status or "running"), now, now, window,
                     repo_key, fingerprint))

            _refresh_binding()
            if int(getattr(c, "rowcount", 0) or 0) == 0:
                try:
                    c.execute(
                        "INSERT INTO grape_t_a2a_dispatch_fingerprint "
                        "(id, repo_key, fingerprint, issue_id, agent_type, event_seq, "
                        "status, window_seconds, first_seen_at, last_seen_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (_row_id(repo_key, fingerprint), repo_key, fingerprint,
                         f"#{num}", str(agent or ""), int(event_seq),
                         str(status or "running"), window, now, now))
                except Exception:  # noqa: BLE001 - 并发插入撞唯一键 → 再 UPDATE
                    db.rollback()
                    _refresh_binding()
            db.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning(f"a2a fingerprint: upsert bind failed seq={event_seq}: {exc}")
        return False


def release_dispatch_fingerprint(repo_key: str, fingerprint: str) -> None:
    if not (repo_key and fingerprint):
        return
    try:
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                "DELETE FROM grape_t_a2a_dispatch_fingerprint "
                "WHERE repo_key=? AND fingerprint=? AND event_seq=0",
                (repo_key, fingerprint))
            db.commit()
        _metrics_fingerprint_inc("release", "released")
    except Exception as exc:
        _metrics_fingerprint_inc("release", "failed")
        log.warning(f"a2a fingerprint: release placeholder failed: {exc}")



def record_fingerprint_skip(repo_key: str, issue_number, agent: str,
                            fingerprint: str, info: dict) -> str:
    _seq = int((info or {}).get("seq") or 0)
    detail = (f"target={agent} fingerprint={fingerprint} existing_seq={_seq} "
              f"status={(info or {}).get('status', '')}")
    try:
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(
            repo_key, "a2a_event", A2A_FINGERPRINT_DUPLICATE_REASON, detail,
            issue_id=f"#{_issue_num(issue_number)}" if issue_number else "")
    except Exception as exc:
        log.warning(f"a2a fingerprint: record skip failed: {exc}")
    return detail


def record_issue_closed_skip(repo_key: str, issue_number, agent: str,
                             state: str = "closed", source: str = "",
                             followup_source: str = "") -> str:
    return record_dispatch_block_skip(
        repo_key, issue_number, agent, A2A_ISSUE_CLOSED_REASON,
        task_status=state, issue_state="closed", source=source,
        source_detail=(f"followup={followup_source}" if followup_source else ""))


def record_dispatch_block_skip(repo_key: str, issue_number, agent: str,
                               code: str, *, task_status: str = "",
                               issue_state: str = "", source: str = "",
                               source_detail: str = "",
                               terminal_type: str = "",
                               gitcode_state: str = "",
                               consistent=None, recoverable=None,
                               ignorable=None) -> str:
    _code = str(code or A2A_ISSUE_CLOSED_REASON)
    detail = (f"target={agent} reason={_code} task_status={task_status or ''} "
              f"issue_state={issue_state or ''} source={source or ''}"
              + (f" state_source_detail={source_detail}" if source_detail else "")
              + (f" terminal_type={terminal_type}" if terminal_type else "")
              + (f" gitcode_state={gitcode_state}" if gitcode_state else "")
              + (f" consistent={bool(consistent)}" if consistent is not None else "")
              + (f" recoverable={bool(recoverable)}" if recoverable is not None else "")
              + (f" ignorable={bool(ignorable)}" if ignorable is not None else ""))
    try:
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(
            repo_key, "a2a_event", _code, detail,
            issue_id=f"#{_issue_num(issue_number)}" if issue_number else "")
    except Exception as exc:
        log.warning(f"a2a fingerprint: record {_code} skip failed: {exc}")
    return detail


def record_closed_prematurely_pr_rework_allow(repo_key: str, issue_number,
                                              agent: str, pr_number,
                                              pr_state: str = "",
                                              compared_head_sha: str = "",
                                              live_head_sha: str = "",
                                              reanchor: bool = False) -> str:
    """Issue #7521：closed-prematurely Issue 放行返工派发的 bypass 审计留痕。

    提前关闭属异常路径，放行后仍须可回溯：落一条 ``event_skipped`` 审计行（原因码
    沿用 ``issue_closed_prematurely``），detail 固定记录目标 agent、关联 PR 状态与
    两侧 head sha，供巡检按 ``bypass_reason`` 统计绕过生命周期的派发。
    """
    detail = (
        f"target={agent} reason={A2A_ISSUE_CLOSED_PREMATURELY_REASON} "
        f"bypass_reason={A2A_PR_REWORK_BYPASS_REASON} "
        f"pr={pr_number or ''} pr_state={pr_state or 'unknown'} "
        f"compared_head_sha={compared_head_sha or '-'} "
        f"live_head_sha={live_head_sha or '-'} reanchor={bool(reanchor)}")
    try:
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(
            repo_key, "a2a_event", A2A_ISSUE_CLOSED_PREMATURELY_REASON, detail,
            issue_id=f"#{_issue_num(issue_number)}" if issue_number else "")
    except Exception as exc:  # noqa: BLE001
        log.warning(
            f"a2a #7521: record closed-prematurely rework allow failed: {exc}")
    return detail


def record_pending_review_fallback(repo_key: str, issue_number, agent: str,
                                   pr_number, repository: str,
                                   block_code: str) -> str:
    detail = (f"target={agent} "
              f"reason={A2A_ISSUE_CLOSED_PENDING_REVIEW_REASON} "
              f"pr={pr_number or ''} repository={repository} "
              f"block_code={block_code} fallback={HANDOFF_RESULT_PENDING_REVIEW}")
    try:
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(
            repo_key, "a2a_event", A2A_ISSUE_CLOSED_PENDING_REVIEW_REASON, detail,
            issue_id=f"#{_issue_num(issue_number)}" if issue_number else "")
    except Exception as exc:
        log.warning(
            f"a2a fingerprint: record pending_review fallback failed: {exc}")
    return detail



A2A_SOURCE_DUPLICATE_REASON = "duplicate_same_source"

_SOURCE_SEQ_KEYS = ("source_event_seq", "source_seq", "ref_seq")
_SOURCE_BIZ_KEYS = ("idempotency_key", "dispatch_fingerprint", "fingerprint")

_SOURCE_SCENE_KEYS = ("target_scene_id", "target_scene", "scene_id")
_SOURCE_NODE_KEYS = ("target_node", "node_id", "node")


def _source_target_scope(payload, target_scene_id: str = "",
                         target_node: str = "") -> tuple:
    _p = payload if isinstance(payload, dict) else {}
    scene = ""
    for _key in _SOURCE_SCENE_KEYS:
        scene = str(_p.get(_key) or "").strip()
        if scene:
            break
    if not scene:
        scene = str(target_scene_id or "").strip()
    node = ""
    for _key in _SOURCE_NODE_KEYS:
        node = str(_p.get(_key) or "").strip()
        if node:
            break
    if not node:
        node = str(target_node or "").strip()
    return scene, node


def _source_seq_and_scope(payload) -> tuple:
    if not isinstance(payload, dict):
        return 0, ""
    for _key in _SOURCE_SEQ_KEYS:
        try:
            _seq = int(payload.get(_key) or 0)
        except (TypeError, ValueError):
            _seq = 0
        if _seq > 0:
            _scope = str(payload.get(f"{_key}_scope")
                         or payload.get("source_seq_scope")
                         or payload.get("ref_seq_scope") or "").strip()
            return _seq, _scope
    return 0, ""


def compute_source_dispatch_key(repository, issue_number, agent, payload,
                                target_scene_id: str = "",
                                target_node: str = "") -> str:
    seq, scope = _source_seq_and_scope(payload)
    scene, node = _source_target_scope(payload, target_scene_id, target_node)
    dims = ""
    if scene:
        dims += f":scene:{scene}"
    if node:
        dims += f":node:{node}"
    if seq > 0:
        basis = f"seq:{scope}:{seq}{dims}"
    else:
        _p = payload if isinstance(payload, dict) else {}
        biz = ""
        for _key in _SOURCE_BIZ_KEYS:
            biz = str(_p.get(_key) or "").strip()
            if biz:
                break
        if not biz:
            return ""
        basis = f"biz:{biz}{dims}"
    repo = str(repository or "").strip().lower()
    num = _issue_num(issue_number)
    role = str(agent or "").strip().lower()
    digest = hashlib.sha256(f"{repo}|{num}|{role}|{basis}".encode("utf-8")).hexdigest()[:32]
    return "a2asrc:" + digest


def claim_source_dispatch(repo_key: str, issue_number, agent: str, payload: dict,
                          event_seq: int, window_seconds: int | None = None,
                          target_scene_id: str = "",
                          target_node: str = "") -> tuple:
    try:
        _seq = int(event_seq or 0)
    except (TypeError, ValueError):
        _seq = 0
    if _seq <= 0:
        return "no_key", 0
    key = compute_source_dispatch_key(
        repo_key, issue_number, agent, payload,
        target_scene_id=target_scene_id, target_node=target_node)
    if not key:
        return "no_key", 0
    kind, info = claim_dispatch_fingerprint(
        repo_key, issue_number, agent, key, window_seconds, bind_event_seq=_seq)
    if kind != "claimed":
        return kind, (info if isinstance(info, dict) else {})
    return "claimed", 0


def record_same_source_skip(repo_key: str, issue_number, agent: str, info: dict,
                            title: str = "", summary: str = "") -> str:
    _seq = 0
    try:
        _seq = int((info or {}).get("seq") or 0)
    except (TypeError, ValueError):
        _seq = 0
    detail = (f"target={agent} existing_seq={_seq} "
              f"status={(info or {}).get('status', '')} "
              f"dedup_reason={(info or {}).get('dedup_reason') or 'same_source'} "
              f"dedup_of_seq={_seq}")
    _t = str(title or "").strip()
    _s = str(summary or "").strip()
    if _t:
        detail += f" title={_t[:80]!r}"
    if _s:
        detail += f" summary={_s[:80]!r}"
    try:
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(
            repo_key, "a2a_event", A2A_SOURCE_DUPLICATE_REASON, detail,
            issue_id=f"#{_issue_num(issue_number)}" if issue_number else "")
    except Exception as exc:
        log.warning(f"a2a same-source: record skip failed: {exc}")
    return detail



CLOSED_ISSUE_STATES = ("closed", "cancelled", "canceled", "done", "completed")


def is_issue_closed_state(state) -> bool:
    if isinstance(state, dict):
        state = state.get("state") or state.get("status") or ""
    return str(state or "").strip().lower() in CLOSED_ISSUE_STATES


def check_issue_closed(repo_key: str, issue_number, state_reader=None) -> tuple:
    if not (repo_key and issue_number):
        return False, "", ""
    if state_reader is not None:
        try:
            _state = state_reader(repo_key, issue_number)
        except Exception as exc:
            log.warning(f"a2a closed gate: injected reader failed: {exc}")
            return False, "", "reader_error"
        return is_issue_closed_state(_state), str(_state or ""), "reader"
    num = _issue_num(issue_number)
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            c.execute("SELECT status FROM issue WHERE repo_key=? AND issue_number=? LIMIT 1",
                      (repo_key, num))
            row = c.fetchone()
        if row and is_issue_closed_state(row[0]):
            return True, str(row[0] or ""), "issue.status"
    except Exception as exc:
        log.warning(f"a2a closed gate: local status read failed: {exc}")
    try:
        from src.domains.runtime.issues_center import _issue_repo_state_closed
        if _issue_repo_state_closed(repo_key, issue_number):
            return True, "closed", "vcs"
    except Exception as exc:
        log.warning(f"a2a closed gate: vcs state read failed: {exc}")
    return False, "", ""


def _read_issue_lifecycle_status(repo_key: str, issue_number) -> tuple:
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            c.execute(
                "SELECT status, completed_reason, stage FROM issue "
                "WHERE repo_key=? AND issue_number=? LIMIT 1",
                (repo_key, _issue_num(issue_number)))
            row = c.fetchone()
        if row:
            return (str(row[0] or "").strip().lower(),
                    str(row[1] or "").strip().lower(),
                    str(row[2] or "").strip().lower())
        return None, "", ""
    except Exception as exc:
        log.warning(f"a2a lifecycle gate: local status read failed: {exc}")
    return "", "", ""


def _vcs_issue_state(repo_key: str, issue_number) -> str:
    try:
        from src.domains.runtime.issues_center import _pr_vcs_client
        from src.domains.runtime.vcs.api_client import _native_issue_number
        client = _pr_vcs_client(repo_key)
        if client is None:
            return "unknown"
        _num = _native_issue_number(str(issue_number).lstrip("#"))
        if not _num:
            return "unknown"
        state = str(client.get_issue_state(_num) or "").strip().lower()
        return state if state in ("open", "closed") else "unknown"
    except Exception as exc:
        log.debug(f"a2a lifecycle gate: vcs state read failed: {exc}")
        return "unknown"


_TERMINAL_TYPE_BY_STATUS = {
    "closed": "closed",
    "done": "closed",
    "completed": "closed",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "invalid": "invalid",
}


def _terminal_type_of(status) -> str:
    return _TERMINAL_TYPE_BY_STATUS.get(str(status or "").strip().lower(), "")


def _apply_terminal_fields(out: dict) -> dict:
    terminal_type = _terminal_type_of(out.get("platform_status"))
    vcs_state = str(out.get("vcs_state") or "")
    platform_closed = bool(out.get("platform_closed"))
    vcs_closed = vcs_state == "closed"
    out["terminal_type"] = terminal_type
    out["gitcode_state"] = vcs_state
    if vcs_state in ("open", "closed"):
        out["consistent"] = (platform_closed == vcs_closed)
    else:
        out["consistent"] = False

    code = str(out.get("code") or "")
    recoverable = bool(out.get("recoverable"))
    nonrecoverable_terminal = (
        code in (A2A_ISSUE_CLOSED_REASON, A2A_ISSUE_CLOSED_PREMATURELY_REASON)
        and not recoverable)
    out["ignorable"] = nonrecoverable_terminal
    if nonrecoverable_terminal:
        out["ignore_code"] = A2A_ISSUE_TERMINAL_IGNORABLE_ERROR_CODE
        out["recovery_action"] = (
            "ignore" if terminal_type == "invalid" else "reopen")
    elif recoverable:
        out["recovery_action"] = "force_retry"
    elif code in (A2A_TASK_FAILED_REASON, A2A_TASK_CANCELLED_REASON):
        out["recovery_action"] = "manual"
    else:
        out["recovery_action"] = "none"
    return out


def _flag_premature_close_if_pending(out: dict, repo_key: str,
                                     issue_number) -> None:
    if out.get("code") != A2A_ISSUE_CLOSED_REASON:
        return
    try:
        from src.domains.runtime.pr_issue_auto_close import (
            has_pending_close_for_issue,
        )
        if has_pending_close_for_issue(repo_key, issue_number):
            out["code"] = A2A_ISSUE_CLOSED_PREMATURELY_REASON
            out["premature"] = True
    except Exception as exc:
        log.debug(f"a2a lifecycle gate: premature probe failed: {exc}")


def check_issue_lifecycle(repo_key: str, issue_number, state_reader=None) -> dict:
    out = {"code": "", "task_status": "", "issue_state": "",
           "platform_status": "", "vcs_state": "", "drift": False,
            "recoverable": False, "state_source": "", "state_source_detail": "",
            "completed_reason": ""}
    if not (repo_key and issue_number):
        return _apply_terminal_fields(out)

    status, completed_reason, stage = _read_issue_lifecycle_status(
        repo_key, issue_number)
    _status_missing = status is None
    out["completed_reason"] = completed_reason
    out["platform_status"] = status or ""
    out["stage"] = stage
    out["platform_closed"] = status in CLOSED_ISSUE_STATES

    if state_reader is not None:
        closed, state, source = check_issue_closed(
            repo_key, issue_number, state_reader)
        vcs_state = "closed" if closed else "open"
        out["vcs_state"] = vcs_state
        out["vcs_closed"] = closed
        if status in ("cancelled", "canceled"):
            out.update({
                "code": (A2A_ISSUE_CLOSED_REASON if closed
                         else A2A_TASK_CANCELLED_REASON),
                "task_status": "cancelled",
                "issue_state": vcs_state,
                "state_source": "reader",
                "drift": not closed,
                "recoverable": not closed,
            })
        elif closed:
            out.update({
                "code": A2A_ISSUE_CLOSED_REASON,
                "task_status": status or str(state or "").strip().lower(),
                "issue_state": "closed",
                "state_source": source,
            })
            _flag_premature_close_if_pending(out, repo_key, issue_number)
        return _apply_terminal_fields(out)

    if _status_missing:
        closed, state, source = check_issue_closed(repo_key, issue_number)
        out["vcs_state"] = "closed" if closed else "unknown"
        out["vcs_closed"] = bool(closed)
        if closed:
            out.update({
                "code": A2A_ISSUE_CLOSED_REASON,
                "task_status": str(state or "").strip().lower() or "closed",
                "issue_state": "closed",
                "state_source": source,
            })
            _flag_premature_close_if_pending(out, repo_key, issue_number)
        return _apply_terminal_fields(out)

    vcs_state = _vcs_issue_state(repo_key, issue_number)
    out["vcs_state"] = vcs_state
    out["vcs_closed"] = vcs_state == "closed"
    platform_closed = bool(out["platform_closed"])

    if status in ("cancelled", "canceled"):
        _real_closed = vcs_state == "closed"
        _drift = vcs_state == "open"
        out.update({
            "code": (A2A_ISSUE_CLOSED_REASON if _real_closed
                     else A2A_TASK_CANCELLED_REASON),
            "task_status": "cancelled",
            "issue_state": vcs_state,
            "state_source": ("vcs" if _real_closed else "platform_task"),
            "state_source_detail": "issue.status",
            "drift": _drift,
            "recoverable": _drift,
        })
        return _apply_terminal_fields(out)

    if platform_closed:
        if vcs_state == "open":
            out.update({
                "code": A2A_ISSUE_STATUS_DRIFT_REASON,
                "task_status": status,
                "issue_state": "open",
                "state_source": "issue.status",
                "drift": True,
                "recoverable": True,
            })
        else:
            out.update({
                "code": A2A_ISSUE_CLOSED_REASON,
                "task_status": status,
                "issue_state": "closed",
                "state_source": "vcs",
                "state_source_detail": "issue.status",
            })
            _flag_premature_close_if_pending(out, repo_key, issue_number)
        return _apply_terminal_fields(out)

    if vcs_state == "closed":
        out.update({
            "code": A2A_ISSUE_CLOSED_REASON,
            "task_status": status or "closed",
            "issue_state": "closed",
            "state_source": "vcs",
            "state_source_detail": "vcs",
        })
    if (not out["code"] and vcs_state == "unknown"
            and status not in ("cancelled", "canceled")):
        closed, state, source = check_issue_closed(repo_key, issue_number)
        if closed:
            out.update({
                "code": A2A_ISSUE_CLOSED_REASON,
                "task_status": status or str(state or "").strip().lower(),
                "issue_state": "closed",
                "state_source": source,
            })
    _flag_premature_close_if_pending(out, repo_key, issue_number)
    return _apply_terminal_fields(out)


_STATE_CONSISTENCY_GUIDANCE = {
    "consistent_open": "平台与 VCS 均为 open，状态一致，可正常交办。",
    "consistent_closed": "平台与 VCS 均为关闭（真实关闭）；如需继续请先 reopen Issue。",
    "drift_recoverable": ("平台已终态但 VCS Issue 仍 open（状态漂移）；"
                          "可用 a2a handoff force=true 立即重发，或先 grape issues "
                          "resume / reopen 恢复平台状态后重试。"),
    "platform_open_vcs_closed": ("平台仍 open 但 VCS Issue 已 closed；"
                                 "VCS 为权威，交办会被拒绝，请先确认 Issue 是否已关闭。"),
    "unknown": "VCS 状态不可读取，无法完成一致性校验；本次按 fail-open 处理。",
}


def check_issue_state_consistency(repo_key: str, issue_number,
                                  state_reader=None) -> dict:
    lifecycle = check_issue_lifecycle(repo_key, issue_number, state_reader)
    platform_status = str(lifecycle.get("platform_status") or "")
    vcs_state = str(lifecycle.get("vcs_state") or "unknown")
    drift = bool(lifecycle.get("drift"))
    platform_closed = bool(lifecycle.get("platform_closed"))
    code = str(lifecycle.get("code") or "")

    if not (repo_key and issue_number):
        verdict = "unknown"
    elif vcs_state == "unknown":
        verdict = "unknown"
    elif drift:
        verdict = "drift_recoverable"
    elif platform_closed and vcs_state == "closed":
        verdict = "consistent_closed"
    elif not platform_closed and vcs_state == "closed":
        verdict = "platform_open_vcs_closed"
    else:
        verdict = "consistent_open"

    return {
        "platform_status": platform_status,
        "platform_stage": str(lifecycle.get("stage") or ""),
        "vcs_state": vcs_state,
        "gitcode_state": vcs_state,
        "terminal_type": str(lifecycle.get("terminal_type") or ""),
        "platform_closed": platform_closed,
        "vcs_closed": vcs_state == "closed",
        "drift": drift,
        "recoverable": bool(lifecycle.get("recoverable")),
        "recovery_action": str(lifecycle.get("recovery_action") or "none"),
        "ignorable": bool(lifecycle.get("ignorable")),
        "ignore_code": str(lifecycle.get("ignore_code") or ""),
        "consistent": verdict in ("consistent_open", "consistent_closed"),
        "verdict": verdict,
        "lifecycle_code": code,
        "guidance": _STATE_CONSISTENCY_GUIDANCE.get(verdict, ""),
    }



A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY = "_closed_followup"

A2A_FOLLOWUP_CONTEXT_MARKERS = (
    "followup", "follow-up", "follow_up",
    "post-merge", "post_merge", "after merge", "after-merge", "aftermerge",
    "reopen", "re-open",
    "re-review", "rereview", "re-review", "recheck", "re-check",
    "复审", "复核", "重新审查", "重新复核", "重新打开", "后续交办",
    "后续 PR", "后续pr", "链式", "qa review", "qa 审查",
)


def detect_followup_semantics(context="", force=False) -> str:
    if force:
        return "force"
    text = str(context or "").strip().lower()
    if not text:
        return ""
    for marker in A2A_FOLLOWUP_CONTEXT_MARKERS:
        if marker in text:
            return f"context:{marker}"
    return ""


def has_followup_semantics(context="", force=False) -> bool:
    return bool(detect_followup_semantics(context, force=force))


def should_allow_closed_dispatch(closed: bool, context="", force=False) -> tuple:
    if not closed:
        return False, ""
    source = detect_followup_semantics(context, force=force)
    return bool(source), source


def closed_issue_alternatives(repository: str = "", issue_number="",
                              agent: str = "", pr_number="") -> list:
    repo = str(repository or "<owner/repo>").strip() or "<owner/repo>"
    num = str(issue_number if issue_number not in (None, "") else "<N>").strip()
    target = str(agent or "qa").strip() or "qa"
    pr = str(pr_number if pr_number not in (None, "") else "<PR>").strip()
    return [
        {
            "kind": "followup",
            "action": "retry_with_followup_context",
            "description": ("在 payload.context 写明后续语义（如「复审」/「重新审查」/"
                            "followup）后重试，服务端将按口径 A 放行派发"),
            "command": (
                "grape a2a handoff --json '{\"agent\":\"%s\",\"payload\":"
                "{\"repository\":\"%s\",\"issue_number\":\"%s\",\"pr_number\":\"%s\","
                "\"context\":\"后续复审：<说明>\"}}'" % (target, repo, num, pr)),
        },
        {
            "kind": "force",
            "action": "retry_with_force",
            "description": "显式 force=true 强制派发（知悉 Issue 已关闭仍要交办）",
            "command": (
                "grape a2a handoff --json '{\"agent\":\"%s\",\"force\":true,\"payload\":"
                "{\"repository\":\"%s\",\"issue_number\":\"%s\",\"pr_number\":\"%s\","
                "\"context\":\"合并后后续处理\"}}'" % (target, repo, num, pr)),
        },
        {
            "kind": "reopen",
            "action": "reopen_issue",
            "description": "先重新打开 Issue（state=open）后再发起交办",
            "command": (
                "grape git-repo issues update --owner %s --repo %s --number %s "
                "--json '{\"state\":\"open\"}'" % (
                    repo.split("/", 1)[0] if "/" in repo else "<owner>",
                    repo.split("/", 1)[1] if "/" in repo else "<repo>", num)),
        },
        {
            "kind": "new_issue",
            "action": "create_new_issue",
            "description": "无法重开原 Issue 时，新建 Issue 承载后续整改并交办",
            "command": (
                "grape git-repo issues create --owner %s --repo %s "
                "--json '{\"title\":\"<后续整改>（承接 #%s）\","
                "\"body\":\"承接已关闭 Issue #%s 的关联 PR %s 整改\"}'" % (
                    repo.split("/", 1)[0] if "/" in repo else "<owner>",
                    repo.split("/", 1)[1] if "/" in repo else "<repo>", num, num, pr)),
        },
        {
            "kind": "pr_level",
            "action": "handoff_via_pr_event",
            "description": ("改用 PR 级交办入口（PR 评论触发 PR 订阅可见性，"
                            "不经 Issue 状态门禁）"),
            "command": (
                "grape git-repo pulls comments create --owner %s --repo %s "
                "--number %s --json '{\"body\":\"[followup] 请复审合并后改动\"}'" % (
                    repo.split("/", 1)[0] if "/" in repo else "<owner>",
                    repo.split("/", 1)[1] if "/" in repo else "<repo>", pr)),
        },
    ]


A2A_REVIEW_AGENTS = ("qa",)

# Issue #7521：返工类交办的目标 Agent。qa 复审发现 Required 后需把整改交办回
# coding；当 Issue 在建 PR 阶段被误提前关闭、而关联 PR 仍 open 时，返工对象是
# PR，故对返工角色按 PR 生命周期放行，并落 bypass 审计。
A2A_PR_REWORK_AGENTS = ("coding",)

_PR_OPEN_STATES = frozenset({"open", "opened", "active"})
_PR_CLOSED_STATES = frozenset({"closed"})
_PR_MERGED_STATES = frozenset({"merged"})


def _pr_lifecycle_state(pr: dict) -> str:
    if not isinstance(pr, dict):
        return "unknown"
    if pr.get("merged") is True or pr.get("merged_at"):
        return "merged"
    state = str(pr.get("state") or pr.get("status") or "").strip().lower()
    if state in _PR_MERGED_STATES:
        return "merged"
    if state in _PR_OPEN_STATES:
        return "open"
    if state in _PR_CLOSED_STATES:
        return "closed"
    return "unknown"


def check_associated_pr_reviewable(repo_key: str, pr_number, pr_reader=None) -> dict:
    """判定关联 PR 是否仍可复核（处于 open）。

    返回 ``{"reviewable": bool, "state": str, "reason": str, "head_sha": str}``。
    ``state`` 是归一化生命周期（open/merged/closed/unknown），``head_sha`` 是远端
    PR 当前 head（``pulls.get head.sha``），供调用方与请求侧 head 比对留痕。
    ``pr_reader`` 供测试/离线注入，签名 ``(repo_key, pr_number) -> pr dict``。读取
    失败或无法确认时 ``reviewable=False``——不能在 VCS 抖动时把「未知」当成
    「有效」而放行派发。
    """
    out = {"reviewable": False, "state": "unknown", "reason": "", "head_sha": ""}
    if not repo_key:
        out["reason"] = "no_repo_key"
        return out
    try:
        pr_num = int(str(pr_number or "").strip().lstrip("#"))
    except (TypeError, ValueError):
        out["reason"] = "invalid_pr_number"
        return out
    if pr_num <= 0:
        out["reason"] = "invalid_pr_number"
        return out
    try:
        if pr_reader is not None:
            pr = pr_reader(repo_key, pr_num)
        else:
            from src.domains.runtime.issues_center import _pr_vcs_client
            client = _pr_vcs_client(repo_key)
            if client is None:
                out["reason"] = "no_client"
                return out
            pr = client.get_pr(pr_num)
    except Exception as exc:
        log.warning(f"a2a closed gate: associated PR read failed "
                    f"{repo_key}/#{pr_num}: {exc}")
        out["reason"] = f"pr_query_failed: {exc}"
        return out
    if isinstance(pr, dict) and pr.get("error"):
        out["reason"] = f"pr_query_failed: {str(pr.get('error'))[:150]}"
        return out
    state = _pr_lifecycle_state(pr)
    out["state"] = state
    out["reviewable"] = state == "open"
    if isinstance(pr, dict):
        _head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        out["head_sha"] = str(_head.get("sha") or "").strip().lower()
    if not out["reviewable"]:
        out["reason"] = f"pr_{state}"
    return out



A2A_COMMENT_ONLY_RECTIFICATION_MARKERS = (
    "comment-only", "comment only", "comments only", "comments-only",
    "comment_only", "comment only rectification", "comment_only_rectification",
    "registration-only", "registration only", "register-only", "register only",
    "registration_only", "registration-only rectification",
    "评论类整改", "评论性整改", "仅评论整改", "只评论整改", "纯评论整改",
    "仅评论类整改", "登记类整改", "仅登记整改", "只登记整改", "纯登记整改",
    "仅登记类整改",
)
A2A_RECTIFICATION_ONLY_QUALIFIERS = (
    "仅评论", "只评论", "纯评论", "评论类",
    "仅登记", "只登记", "纯登记", "登记类",
)
A2A_RECTIFICATION_SEMANTICS = (
    "整改", "rectification",
)
A2A_NO_CODE_CHANGE_RE = NO_CODE_CHANGE_RE


def detect_comment_only_rectification(payload=None) -> str:
    _payload = payload if isinstance(payload, dict) else {}
    for key in ("context", "message", "summary", "description",
                "rectification_kind"):
        value = str(_payload.get(key) or "").strip().lower()
        if not value:
            continue
        for marker in A2A_COMMENT_ONLY_RECTIFICATION_MARKERS:
            if marker in value:
                return f"{key}:{marker}"
        if (any(m in value for m in A2A_RECTIFICATION_ONLY_QUALIFIERS)
                and any(m in value for m in A2A_RECTIFICATION_SEMANTICS)):
            return f"{key}:qualifier+rectify"
        if A2A_NO_CODE_CHANGE_RE.search(value) and has_followup_semantics(value):
            return f"{key}:no_code_change+followup"
    return ""
