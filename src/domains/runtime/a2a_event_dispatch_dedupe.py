from __future__ import annotations

import hashlib
import os
import time
import uuid

from src.kernel.config import log

TABLE = "grape_t_a2a_event_dispatch"

DEFAULT_WINDOW_SECONDS = 600
_RETRYABLE_STATUSES = (
    "failed", "cancelled", "canceled", "timeout", "timeout_failed", "superseded",
)
_ACTIVE_STATUSES = (
    "running", "queued", "dispatched", "pending", "processing", "in_progress",
)
_PURGE_INTERVAL_SECONDS = float(
    os.environ.get("GRAPE_A2A_PURGE_INTERVAL_SECONDS", "300") or 300)

DISPATCH_KEY_PAYLOAD_FIELD = "_a2a_dispatch_key"
DUPLICATE_A2A_EVENT_DISPATCH_REASON = "duplicate_a2a_event_dispatch"

_last_purge_at = 0.0
_CREATION_BIND_GRACE_SECONDS = float(
    os.environ.get("GRAPE_A2A_CREATION_BIND_GRACE_SECONDS", "2") or 2)


def _rt_pair():
    from src.kernel.owner_db import db_pair
    return db_pair("runtime")


def _ensure_table() -> None:
    from src.domains.runtime.migrations.a2a_event_dispatch_dedupe import DDL
    db, lock = _rt_pair()
    with lock:
        c = db.cursor()
        c.execute(DDL)
        db.commit()


def _pr_ident(pr_number) -> str:
    return str(pr_number or "").strip().lstrip("#")


def _norm_sha(value) -> str:
    return str(value or "").strip().lower()


def _norm_agent(value) -> str:
    return str(value or "").strip().lower()


def _window_seconds(window_seconds=None) -> float:
    if window_seconds is not None:
        try:
            _val = float(window_seconds)
            if _val > 0:
                return _val
        except (TypeError, ValueError):
            pass
    try:
        from src.domains.runtime.pipeline.event_pipeline import (
            _pr_review_dedupe_window_seconds,
        )
        return float(_pr_review_dedupe_window_seconds())
    except Exception:
        return float(DEFAULT_WINDOW_SECONDS)


def compute_a2a_event_dispatch_key(repo_key: str, pr_number, head_sha,
                                   agent: str, event_seq: int = 0,
                                   round_number: int = 0) -> str:
    _repo = str(repo_key or "").strip()
    _pr = _pr_ident(pr_number)
    _head = _norm_sha(head_sha)
    _agent = _norm_agent(agent)
    if _repo and _pr and _head:
        basis = f"{_repo}|pr:{_pr}|head:{_head}|agent:{_agent}|round:{int(round_number or 0)}"
        return "a2aev:" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]
    try:
        _seq = int(event_seq or 0)
    except (TypeError, ValueError):
        _seq = 0
    if _repo and _seq > 0:
        basis = f"{_repo}|seq:{_seq}|agent:{_agent}"
        return "a2aseq:" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]
    return ""


def a2a_dispatch_identity(payload: dict) -> dict:
    _p = payload if isinstance(payload, dict) else {}
    pr = _pr_ident(_p.get("pr_number"))
    head = ""
    round_number = 0
    try:
        from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
            _event_head_sha,
            event_idempotency_key,
            event_round,
        )
        head = _norm_sha(_event_head_sha(_p))
        round_number = event_round(
            _p, event_idempotency_key(_p, str(_p.get("idempotency_key") or "")))
    except Exception as exc:
        log.warning(f"a2a event dispatch: identity resolve failed: {exc}")
        for _key in ("_review_head_sha", "review_head_sha", "head_sha",
                     "delivery_sha", "_qa_verdict_head_sha",
                     "_qa_verdict_live_head_sha", "reviewed_head_sha",
                     "reviewed_version", "target_version"):
            _val = _norm_sha(_p.get(_key))
            if len(_val) >= 7:
                head = _val
                break
    return {"pr_number": pr, "head_sha": head, "round": int(round_number or 0)}


def compute_dispatch_key_for_payload(repo_key: str, payload: dict,
                                     agent: str, event_seq: int = 0) -> str:
    ident = a2a_dispatch_identity(payload)
    return compute_a2a_event_dispatch_key(
        repo_key, ident["pr_number"], ident["head_sha"], agent,
        event_seq=event_seq, round_number=ident["round"])


def _event_status(db, seq: int) -> str:
    if seq <= 0:
        return ""
    try:
        c = db.cursor()
        c.execute("SELECT status FROM events WHERE seq=?", (int(seq),))
        row = c.fetchone()
        return str(row[0] or "") if row else ""
    except Exception:
        return ""


def _event_status_of(seq: int) -> str:
    if seq <= 0:
        return ""
    try:
        db, lock = _rt_pair()
        with lock:
            return _event_status(db, seq)
    except Exception:
        return ""


def _reclaimable(event_status: str, *, unbound: bool, stale: bool,
                 running: bool, new_seq: int,
                 creation_grace_elapsed: bool = False) -> bool:
    return (
        event_status in _RETRYABLE_STATUSES
        or (unbound and (stale or new_seq > 0 or creation_grace_elapsed))
        or (stale and not running))


def find_a2a_event_dispatch(repo_key: str, dispatch_key: str) -> dict:
    if not (repo_key and dispatch_key):
        return {}
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                f"SELECT id, pr_number, head_sha, agent_type, event_seq, status, "
                f"created_at, updated_at FROM {TABLE} "
                "WHERE repo_key=? AND dispatch_key=? LIMIT 1",
                (repo_key, dispatch_key))
            row = c.fetchone()
        if not row:
            return {}
        return {"id": str(row[0] or ""), "pr_number": str(row[1] or ""),
                "head_sha": str(row[2] or ""), "agent_type": str(row[3] or ""),
                "event_seq": int(row[4] or 0), "status": str(row[5] or ""),
                "created_at": float(row[6] or 0), "updated_at": float(row[7] or 0),
                "dispatch_key": dispatch_key}
    except Exception as exc:
        log.warning(f"a2a event dispatch: read failed key={dispatch_key}: {exc}")
        return {}


def _await_bound_seq(repo_key: str, dispatch_key: str, timeout: float) -> int:
    deadline = time.time() + max(float(timeout or 0), 0.0)
    while True:
        row = find_a2a_event_dispatch(repo_key, dispatch_key)
        if not row:
            return 0
        seq = int(row.get("event_seq") or 0)
        if seq > 0:
            return seq
        if time.time() >= deadline:
            return 0
        time.sleep(0.05)


def claim_a2a_event_dispatch(repo_key: str, dispatch_key: str, *,
                             pr_number="", head_sha="", agent="",
                             event_seq: int = 0,
                             window_seconds=None) -> tuple:
    if not (repo_key and dispatch_key):
        return "no_key", {}
    try:
        seq = int(event_seq or 0)
    except (TypeError, ValueError):
        seq = 0
    window = _window_seconds(window_seconds)
    now = time.time()
    cutoff = now - window
    _creation_grace_elapsed = False
    if seq <= 0:
        _bound = _await_bound_seq(repo_key, dispatch_key, _CREATION_BIND_GRACE_SECONDS)
        if _bound > 0:
            _row = find_a2a_event_dispatch(repo_key, dispatch_key)
            _bound_status = _event_status_of(_bound) or str(_row.get("status") or "")
            _bound_stale = float(_row.get("created_at") or 0) < cutoff
            if not _reclaimable(
                    _bound_status, unbound=False, stale=_bound_stale,
                    running=_bound_status in _ACTIVE_STATUSES, new_seq=0):
                return "duplicate", {
                    "seq": _bound, "status": _bound_status,
                    "dispatch_key": dispatch_key}
        else:
            _creation_grace_elapsed = True
    _row = {
        "pr_number": _pr_ident(pr_number),
        "head_sha": _norm_sha(head_sha),
        "agent_type": _norm_agent(agent),
    }
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                f"SELECT id, event_seq, status, created_at FROM {TABLE} "
                "WHERE repo_key=? AND dispatch_key=? LIMIT 1",
                (repo_key, dispatch_key))
            row = c.fetchone()
            if row:
                old_id, old_seq, old_status, old_created = (
                    str(row[0] or ""), int(row[1] or 0), str(row[2] or ""),
                    float(row[3] or 0))
                event_status = _event_status(db, old_seq) or old_status
                stale = old_created < cutoff
                _unbound = old_seq == 0
                _running = old_seq > 0 and event_status in _ACTIVE_STATUSES
                _can_take = _reclaimable(
                    event_status, unbound=_unbound, stale=stale,
                    running=_running, new_seq=seq,
                    creation_grace_elapsed=_creation_grace_elapsed)
                if _can_take:
                    c.execute(
                        f"UPDATE {TABLE} SET event_seq=?, status=?, pr_number=?, "
                        f"head_sha=?, agent_type=?, created_at=?, updated_at=? "
                        "WHERE id=? AND event_seq=?",
                        (seq, "dispatched" if seq > 0 else "claimed",
                         _row["pr_number"], _row["head_sha"], _row["agent_type"],
                         now, now, old_id, old_seq))
                    won = int(getattr(c, "rowcount", 0) or 0) > 0
                    db.commit()
                    if won:
                        return "claimed", {}
                    return "duplicate", {
                        "seq": old_seq, "status": event_status,
                        "dispatch_key": dispatch_key}
                if seq > 0 and old_seq == seq:
                    if old_status in ("", "registered", "claimed"):
                        c.execute(
                            f"UPDATE {TABLE} SET status='dispatched', updated_at=? "
                            "WHERE id=?", (now, old_id))
                        db.commit()
                        return "claimed", {}
                    return "duplicate", {
                        "seq": old_seq, "status": event_status or old_status,
                        "dispatch_key": dispatch_key}
                return "duplicate", {
                    "seq": old_seq, "status": event_status,
                    "dispatch_key": dispatch_key}
            try:
                c.execute(
                    f"INSERT INTO {TABLE} "
                    "(id, repo_key, dispatch_key, pr_number, head_sha, agent_type, "
                    "event_seq, status, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, repo_key, dispatch_key,
                     _row["pr_number"], _row["head_sha"], _row["agent_type"],
                     seq, "dispatched" if seq > 0 else "claimed", now, now))
                db.commit()
                return "claimed", {}
            except Exception:
                try:
                    db.rollback()
                except Exception:
                    pass
            c.execute(
                f"SELECT event_seq, status FROM {TABLE} "
                "WHERE repo_key=? AND dispatch_key=? LIMIT 1",
                (repo_key, dispatch_key))
            row2 = c.fetchone()
        if row2:
            _seq2 = int(row2[0] or 0)
            return "duplicate", {
                "seq": _seq2,
                "status": _event_status(db, _seq2) or str(row2[1] or ""),
                "dispatch_key": dispatch_key}
        return "claimed", {}
    except Exception as exc:
        log.warning(f"a2a event dispatch: claim failed (allow): "
                    f"repo={repo_key} key={dispatch_key}: {exc}")
        return "degraded", {}


def bind_a2a_event_dispatch(repo_key: str, dispatch_key: str, event_seq: int,
                            status: str = "registered", *,
                            pr_number="", head_sha="", agent="") -> bool:
    if not (repo_key and dispatch_key and event_seq):
        return False
    try:
        _ensure_table()
        now = time.time()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                f"UPDATE {TABLE} SET "
                "event_seq=CASE WHEN event_seq=0 THEN ? ELSE event_seq END, "
                "status=CASE WHEN event_seq=0 THEN ? ELSE status END, "
                "pr_number=CASE WHEN pr_number='' THEN ? ELSE pr_number END, "
                "head_sha=CASE WHEN head_sha='' THEN ? ELSE head_sha END, "
                "agent_type=CASE WHEN agent_type='' THEN ? ELSE agent_type END, "
                "updated_at=? WHERE repo_key=? AND dispatch_key=?",
                (int(event_seq), str(status or "registered"),
                 _pr_ident(pr_number), _norm_sha(head_sha), _norm_agent(agent),
                 now, repo_key, dispatch_key))
            won = int(getattr(c, "rowcount", 0) or 0) > 0
            db.commit()
        return won
    except Exception as exc:
        log.warning(f"a2a event dispatch: bind failed seq={event_seq}: {exc}")
        return False


def release_a2a_event_dispatch(repo_key: str, dispatch_key: str,
                               event_seq: int = 0) -> None:
    if not (repo_key and dispatch_key):
        return
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            if int(event_seq or 0) > 0:
                c.execute(
                    f"DELETE FROM {TABLE} WHERE repo_key=? AND dispatch_key=? "
                    "AND event_seq=?", (repo_key, dispatch_key, int(event_seq)))
            else:
                c.execute(
                    f"DELETE FROM {TABLE} WHERE repo_key=? AND dispatch_key=? "
                    "AND event_seq=0", (repo_key, dispatch_key))
            db.commit()
    except Exception as exc:
        log.warning(f"a2a event dispatch: release failed key={dispatch_key}: {exc}")


def purge_stale_a2a_event_dispatch(window_seconds=None, *, force: bool = False) -> int:
    global _last_purge_at
    now = time.time()
    if not force and now - _last_purge_at < _PURGE_INTERVAL_SECONDS:
        return 0
    window = _window_seconds(window_seconds)
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            placeholders = ",".join("?" for _ in _ACTIVE_STATUSES)
            c.execute(
                f"DELETE FROM {TABLE} WHERE created_at<? AND ("
                "event_seq=0 OR event_seq NOT IN ("
                f"SELECT seq FROM events WHERE status IN ({placeholders})))",
                (now - window,) + tuple(_ACTIVE_STATUSES))
            n = c.rowcount
            db.commit()
        _last_purge_at = now
        return int(n or 0)
    except Exception as exc:
        log.warning(f"a2a event dispatch: purge failed: {exc}")
        return 0
