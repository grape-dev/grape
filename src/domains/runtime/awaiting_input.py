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