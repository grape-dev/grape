from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.issue_ident import (
    canonical_issue_ref,
    native_issue_number,
    normalize_issue_ident,
)
from src.kernel.owner_db import db_pair

AWAITING_INPUT_STATUS = "awaiting_input"
AWAITING_INPUT_WARN_HOURS = 24
AWAITING_INPUT_SLA_HOURS = 72
DECLARATION_EVENT_TYPE = "awaiting_input_declared"
LEAVE_EVENT_TYPES = ("a2a_event",)

_NO_QUESTION_RE = re.compile(
    r"(无需(?:用户)?(?:任何)?澄清"
    r"|无待答问题"
    r"|无需用户(?:确认|判断|回答)"
    r"|不需要(?:用户)?澄清"
    r"|no\s+(?:further\s+)?clarification\s+(?:is\s+)?(?:needed|required)"
    r"|clarification\s+not\s+(?:needed|required))",
    re.IGNORECASE,
)


def classify_pending_question(questions) -> bool:
    text = str(questions or "").strip()
    if not text:
        return False
    return not _NO_QUESTION_RE.search(text)


def native_issue_key(issue_number):
    norm = normalize_issue_ident(issue_number)
    return native_issue_number(norm) if norm else ""


def issue_event_ref(issue_number) -> str:
    norm = normalize_issue_ident(issue_number)
    return canonical_issue_ref(norm) if norm else ""


def record_declaration(repo_key: str, issue_number, questions) -> bool:
    num = native_issue_key(issue_number)
    ref = issue_event_ref(issue_number)
    if not repo_key or not num:
        return False
    text = str(questions or "").strip()
    payload = {
        "pending_question": classify_pending_question(text),
        "questions": text[:2000],
    }
    try:
        from src.domains.runtime.event_store import append_event
        seq = append_event(
            repo_key, DECLARATION_EVENT_TYPE,
            title="等待用户输入已声明",
            issue_id=ref, agent_type="", source="grape", actor="",
            summary=("有待答问题" if payload["pending_question"] else "无待答问题（挂起）"),
            payload=payload, status="completed", entity_type="issue")
        return int(seq or 0) > 0
    except Exception as e:  # noqa: BLE001
        log.warning(f"[awaiting-input] record declaration failed {repo_key}/#{num}: {e}")
        return False


def read_state(repo_key: str, issue_number) -> dict:
    num = native_issue_key(issue_number)
    ref = issue_event_ref(issue_number)
    out = {"status": "", "since": "", "age_hours": None,
           "pending_question": True, "episode": "", "user_id": "",
           "read_failed": False}
    if not repo_key or not num:
        return out
    since_raw = ""
    episode = 0
    try:
        db, db_lock = db_pair("runtime")
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT status, updated_at, user_id FROM issue "
                "WHERE repo_key=? AND issue_number=? ORDER BY id DESC LIMIT 1",
                (repo_key, num))
            row = c.fetchone()
            if row:
                out["status"] = (row[0] or "").strip()
                since_raw = (row[1] or "").strip()
                out["user_id"] = str(row[2] or "")
            c.execute(
                "SELECT seq, created_at, payload FROM events "
                "WHERE repo_key=? AND issue_id=? AND event_type=? "
                "ORDER BY seq DESC LIMIT 1",
                (repo_key, ref, DECLARATION_EVENT_TYPE))
            ev = c.fetchone()
            has_declaration = ev is not None
            if ev:
                decl_seq = int(ev[0] or 0)
                placeholders = ",".join("?" for _ in LEAVE_EVENT_TYPES)
                c.execute(
                    f"SELECT seq FROM events WHERE repo_key=? AND issue_id=? "
                    f"AND event_type IN ({placeholders}) ORDER BY seq DESC LIMIT 1",
                    (repo_key, ref) + LEAVE_EVENT_TYPES)
                left = c.fetchone()
                if left and int(left[0] or 0) > decl_seq:
                    ev = None
                else:
                    episode = decl_seq
            if ev:
                since_raw = (ev[1] or "").strip() or since_raw
                try:
                    body = json.loads(ev[2] or "{}")
                except Exception:  # noqa: BLE001
                    body = {}
                if isinstance(body, dict) and isinstance(
                        body.get("pending_question"), bool):
                    out["pending_question"] = body["pending_question"]
            elif not has_declaration:
                c.execute(
                    "SELECT result FROM events WHERE repo_key=? AND issue_id=? "
                    "AND result IS NOT NULL AND result != '' ORDER BY seq DESC LIMIT 1",
                    (repo_key, ref))
                legacy = c.fetchone()
                if legacy and str(legacy[0] or "").strip():
                    out["pending_question"] = classify_pending_question(legacy[0])
    except Exception as e:  # noqa: BLE001
        log.warning(f"[awaiting-input] read state failed {repo_key}/#{num}: {e}")
        out["read_failed"] = True
        return out
    out["episode"] = str(episode) if episode else ""
    out["since"] = since_raw
    ts = parse_ts(since_raw)
    if ts is not None:
        out["age_hours"] = round(
            max(0.0, (datetime.now(timezone.utc) - ts).total_seconds() / 3600), 2)
    return out


def read_states_bulk(pairs) -> dict:
    """批量读取多组 ``(repo_key, issue_number)`` 的 awaiting_input 状态。"""
    requested = []
    seen = set()
    for repo_key, issue_number in pairs or []:
        repo = str(repo_key or "").strip()
        num = native_issue_key(issue_number)
        key = (repo, num)
        if not repo or not num or key in seen:
            continue
        seen.add(key)
        requested.append((repo, num, issue_event_ref(issue_number)))
    result = {key: {"status": "", "since": "", "age_hours": None,
                    "pending_question": True, "episode": "", "user_id": "",
                    "read_failed": False} for key in seen}
    if not requested:
        return result
    by_repo: dict = {}
    for repo, num, ref in requested:
        by_repo.setdefault(repo, []).append((num, ref))
    try:
        db, db_lock = db_pair("runtime")
        with db_lock:
            c = db.cursor()
            leave_ph = ",".join("?" for _ in LEAVE_EVENT_TYPES)
            for repo, items in by_repo.items():
                nums = [num for num, _ref in items]
                refs = [ref for _num, ref in items]
                num_ph = ",".join("?" for _ in nums)
                ref_ph = ",".join("?" for _ in refs)
                c.execute(
                    f"SELECT issue_number, status, updated_at, user_id FROM issue "
                    f"WHERE repo_key=? AND issue_number IN ({num_ph}) ORDER BY id ASC",
                    (repo,) + tuple(nums))
                issue_rows = {}
                for r in (c.fetchall() or []):
                    issue_rows[str(r[0] or "").strip()] = (
                        (r[1] or "").strip(), (r[2] or "").strip(),
                        str(r[3] or ""))
                c.execute(
                    f"SELECT issue_id, seq, created_at, payload FROM events "
                    f"WHERE repo_key=? AND event_type=? AND issue_id IN ({ref_ph}) "
                    f"ORDER BY seq ASC",
                    (repo, DECLARATION_EVENT_TYPE) + tuple(refs))
                decl_latest = {}
                for r in (c.fetchall() or []):
                    decl_latest[str(r[0] or "").strip()] = r
                c.execute(
                    f"SELECT issue_id, seq FROM events WHERE repo_key=? "
                    f"AND event_type IN ({leave_ph}) AND issue_id IN ({ref_ph}) "
                    f"ORDER BY seq ASC",
                    (repo,) + tuple(LEAVE_EVENT_TYPES) + tuple(refs))
                leave_latest = {}
                for r in (c.fetchall() or []):
                    k = str(r[0] or "").strip()
                    seq = int(r[1] or 0)
                    if seq > leave_latest.get(k, 0):
                        leave_latest[k] = seq
                c.execute(
                    f"SELECT issue_id, result FROM events WHERE repo_key=? "
                    f"AND issue_id IN ({ref_ph}) AND result IS NOT NULL "
                    f"AND result != '' ORDER BY seq ASC",
                    (repo,) + tuple(refs))
                legacy_latest = {}
                for r in (c.fetchall() or []):
                    legacy_latest[str(r[0] or "").strip()] = r[1]
                for num, ref in items:
                    out = result[(repo, num)]
                    irow = issue_rows.get(str(num))
                    since_raw = ""
                    if irow:
                        out["status"], since_raw, out["user_id"] = irow
                    ev = decl_latest.get(ref)
                    has_declaration = ev is not None
                    episode = 0
                    if ev is not None:
                        decl_seq = int(ev[1] or 0)
                        if leave_latest.get(ref, 0) > decl_seq:
                            ev = None
                        else:
                            episode = decl_seq
                    if ev is not None:
                        since_raw = (ev[2] or "").strip() or since_raw
                        try:
                            body = json.loads(ev[3] or "{}")
                        except Exception:  # noqa: BLE001
                            body = {}
                        if isinstance(body, dict) and isinstance(
                                body.get("pending_question"), bool):
                            out["pending_question"] = body["pending_question"]
                    elif not has_declaration:
                        legacy = legacy_latest.get(ref)
                        if legacy is not None and str(legacy).strip():
                            out["pending_question"] = classify_pending_question(legacy)
                    out["episode"] = str(episode) if episode else ""
                    out["since"] = since_raw
                    ts = parse_ts(since_raw)
                    if ts is not None:
                        out["age_hours"] = round(
                            max(0.0, (datetime.now(timezone.utc) - ts).total_seconds() / 3600), 2)
    except Exception as e:  # noqa: BLE001
        log.warning(f"[awaiting-input] bulk read state failed: {e}")
        for key in result:
            result[key]["read_failed"] = True
        return result
    return result


def has_live_tasks_bulk(pairs) -> dict:
    """批量探测多组 ``(repo_key, issue_number)`` 是否存在活跃任务。"""
    from src.kernel.task_states import ACTIVE_TASK_STATUSES
    result: dict = {}
    by_repo: dict = {}
    for repo_key, issue_number in pairs or []:
        repo = str(repo_key or "").strip()
        num = native_issue_key(issue_number)
        ref = issue_event_ref(issue_number)
        if not repo or not num:
            continue
        result[(repo, num)] = False
        by_repo.setdefault(repo, set()).add(ref)
    if not result:
        return result
    placeholders = ",".join("?" for _ in ACTIVE_TASK_STATUSES)
    try:
        db, db_lock = db_pair("runtime")
        with db_lock:
            c = db.cursor()
            for repo, refs in by_repo.items():
                ref_ph = ",".join("?" for _ in refs)
                c.execute(
                    f"SELECT DISTINCT issue_id FROM agent_tasks WHERE repo_key=? "
                    f"AND status IN ({placeholders}) AND issue_id IN ({ref_ph})",
                    (repo,) + tuple(ACTIVE_TASK_STATUSES) + tuple(sorted(refs)))
                live = {str(r[0] or "").strip() for r in (c.fetchall() or [])}
                for key in result:
                    if key[0] == repo and issue_event_ref(key[1]) in live:
                        result[key] = True
    except Exception as e:  # noqa: BLE001
        log.warning(f"[awaiting-input] bulk live task probe failed: {e}")
        return {key: True for key in result}
    return result


def has_live_task(repo_key: str, issue_number) -> bool:
    from src.kernel.task_states import ACTIVE_TASK_STATUSES
    num = native_issue_key(issue_number)
    ref = issue_event_ref(issue_number)
    if not repo_key or not num:
        return False
    placeholders = ",".join("?" for _ in ACTIVE_TASK_STATUSES)
    try:
        db, db_lock = db_pair("runtime")
        with db_lock:
            c = db.cursor()
            c.execute(
                f"SELECT 1 FROM agent_tasks WHERE repo_key=? AND issue_id=? "
                f"AND status IN ({placeholders}) LIMIT 1",
                (repo_key, ref) + ACTIVE_TASK_STATUSES)
            return c.fetchone() is not None
    except Exception as e:  # noqa: BLE001
        log.warning(f"[awaiting-input] live task probe failed {repo_key}/#{num}: {e}")
        return True


def is_awaiting_input_exempt(repo_key: str, issue_number) -> bool:
    st = read_state(repo_key, issue_number)
    if st.get("read_failed"):
        return True
    if st.get("status") != AWAITING_INPUT_STATUS:
        return False
    if not st.get("pending_question"):
        return False
    age = st.get("age_hours")
    if age is None:
        return True
    return age <= AWAITING_INPUT_SLA_HOURS


def parse_ts(raw: str):
    from src.kernel.time_utils import normalize_event_time
    s = normalize_event_time(raw)
    if not s or not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)