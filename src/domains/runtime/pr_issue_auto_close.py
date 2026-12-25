
import os
import re
from datetime import datetime, timedelta, timezone

from src.kernel.config import log
from src.kernel.owner_db import db_pair
from src.kernel.issue_ident import native_issue_number, normalize_issue_ident

db, db_lock = db_pair("runtime")

_PENDING = "pending"
_CLOSING = "closing"
_CLOSED = "closed"
_FAILED = "failed"


def _env_int(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name, ""))
        return v if v > 0 else default
    except (TypeError, ValueError):
        return default


_STALE_CLOSING_SECONDS = _env_int("STALE_CLOSING_SECONDS", 600)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _stale_closing_before() -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=_STALE_CLOSING_SECONDS)).isoformat()


def _norm_issue_numbers(issue_numbers) -> list[str]:
    out: list[str] = []
    for n in issue_numbers or []:
        ident = normalize_issue_ident(n) if n not in (None, "") else ""
        if ident and ident not in out:
            out.append(str(ident))
    return out


def register_pending_close(repo_key: str, pr_number, issue_numbers,
                           reason: str = "") -> int:
    try:
        pr_num = int(str(pr_number).strip())
    except (TypeError, ValueError):
        return 0
    if not repo_key or pr_num <= 0:
        return 0
    idents = _norm_issue_numbers(issue_numbers)
    if not idents:
        return 0
    now = _now()
    try:
        with db_lock:
            c = db.cursor()
            for ident in idents:
                c.execute(
                    "DELETE FROM grape_t_pr_issue_auto_close "
                    "WHERE repo_key=? AND pr_number=? AND issue_number=? AND reason=?",
                    (repo_key, pr_num, ident, reason or ""))
                c.execute(
                    "INSERT INTO grape_t_pr_issue_auto_close "
                    "(repo_key, pr_number, issue_number, status, reason, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (repo_key, pr_num, ident, _PENDING, reason or "", now, now))
            db.commit()
        log.info(f"pr auto-close: registered pending repo={repo_key} pr=#{pr_num} "
                 f"issues={idents}")
        return len(idents)
    except Exception as e:
        log.warning(f"pr auto-close: register pending failed repo={repo_key} "
                    f"pr=#{pr_num}: {e}")
        return 0


def has_pending_close_for_issue(repo_key: str, issue_number) -> bool:
    ident = _norm_issue_numbers([issue_number])
    if not repo_key or not ident:
        return False
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT 1 FROM grape_t_pr_issue_auto_close "
                "WHERE repo_key=? AND issue_number=? AND status IN (?, ?) LIMIT 1",
                (repo_key, ident[0], _PENDING, _CLOSING))
            return c.fetchone() is not None
    except Exception as e:
        log.debug(f"pr auto-close: pending probe failed {repo_key}/#{issue_number}: {e}")
        return False


def was_autoclosed_on_merge(repo_key: str, issue_number) -> bool:
    ident = _norm_issue_numbers([issue_number])
    if not repo_key or not ident:
        return False
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT 1 FROM grape_t_pr_issue_auto_close "
                "WHERE repo_key=? AND issue_number=? AND status=? AND reason='merged' LIMIT 1",
                (repo_key, ident[0], _CLOSED))
            return c.fetchone() is not None
    except Exception as e:
        log.debug(f"pr auto-close: merged-close probe failed {repo_key}/#{issue_number}: {e}")
        return False


def registered_issue_numbers(repo_key: str, pr_number) -> list[str]:
    try:
        pr_num = int(str(pr_number).strip())
    except (TypeError, ValueError):
        return []
    if not repo_key or pr_num <= 0:
        return []
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT DISTINCT issue_number FROM grape_t_pr_issue_auto_close "
                "WHERE repo_key=? AND pr_number=? AND status IN (?, ?, ?)",
                (repo_key, pr_num, _PENDING, _CLOSING, _CLOSED))
            return [str(r[0]) for r in c.fetchall()]
    except Exception as e:
        log.debug(f"pr auto-close: registered issues read failed {repo_key} pr=#{pr_number}: {e}")
        return []


def _client_for(repo_key: str):
    try:
        from src.domains.runtime.issues_center import _pr_vcs_client
        return _pr_vcs_client(repo_key)
    except Exception as e:
        log.warning(f"pr auto-close: vcs client resolve failed {repo_key}: {e}")
        return None


def _mark(repo_key: str, pr_num: int, ident: str, status: str, reason: str) -> None:
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_t_pr_issue_auto_close SET status=?, reason=?, updated_at=? "
                "WHERE repo_key=? AND pr_number=? AND issue_number=?",
                (status, reason, _now(), repo_key, pr_num, ident))
            db.commit()
    except Exception as e:
        log.warning(f"pr auto-close: mark {status} failed {repo_key} pr=#{pr_num} "
                    f"issue=#{ident}: {e}")


def _claim(repo_key: str, pr_num: int, ident: str) -> bool:
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_t_pr_issue_auto_close SET status=?, updated_at=? "
                "WHERE repo_key=? AND pr_number=? AND issue_number=? AND ("
                "status IN (?, ?) OR (status=? AND updated_at<?))",
                (_CLOSING, _now(), repo_key, pr_num, ident,
                 _PENDING, _FAILED, _CLOSING, _stale_closing_before()))
            claimed = c.rowcount == 1
            db.commit()
        return claimed
    except Exception as e:
        log.warning(f"pr auto-close: claim failed {repo_key} pr=#{pr_num} "
                    f"issue=#{ident}: {e}")
        return False


def _pending_rows(repo_key: str, pr_num: int) -> list[str]:
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT issue_number FROM grape_t_pr_issue_auto_close "
                "WHERE repo_key=? AND pr_number=? AND ("
                "status IN (?, ?) OR (status=? AND updated_at<?))",
                (repo_key, pr_num, _PENDING, _FAILED, _CLOSING,
                 _stale_closing_before()))
            out: list[str] = []
            while True:
                row = c.fetchone()
                if not row:
                    break
                out.append(str(row[0]))
            return out
    except Exception as e:
        log.debug(f"pr auto-close: list retryable failed {repo_key} pr=#{pr_num}: {e}")
        return []


def _defer_close_for_downstream_sre(repo_key: str, ident: str) -> bool:
    try:
        from src.api.session_store import get_issue_scene
        scene_id, _ = get_issue_scene(repo_key, f"#{str(ident).lstrip('#')}")
        if not scene_id:
            return False
        from src.domains.runtime.task_type_routing import scene_nodes
        nodes = scene_nodes(scene_id, repo_key)
        if not any(str(n.get("id") or n.get("tag") or "").strip() == "sre"
                   and n.get("enabled", True) for n in nodes):
            return False
        from src.domains.runtime.issues_center import issue_pending_release
        return issue_pending_release(repo_key, ident)
    except Exception as e:
        log.warning(f"pr auto-close: downstream sre gate failed {repo_key}/#{ident}: {e}")
        return False


def close_pending_on_merge(repo_key: str, pr_number) -> dict:
    result = {"closed": [], "failed": [], "skipped": []}
    try:
        pr_num = int(str(pr_number).strip())
    except (TypeError, ValueError):
        return result
    if not repo_key or pr_num <= 0:
        return result
    idents = _pending_rows(repo_key, pr_num)
    if not idents:
        return result
    client = _client_for(repo_key)
    if client is None:
        log.warning(f"pr auto-close: no vcs client for {repo_key} pr=#{pr_num}; "
                    f"keep pending rows for retry")
        return result
    for ident in idents:
        if not _claim(repo_key, pr_num, ident):
            result["skipped"].append(ident)
            continue
        try:
            state = client.get_issue_state(ident)
        except Exception as e:
            state = ""
            log.warning(f"pr auto-close: get state failed {repo_key} issue=#{ident}: {e}")
        if state == "closed":
            _mark(repo_key, pr_num, ident, _CLOSED, "already_closed")
            result["closed"].append(ident)
            continue
        if _defer_close_for_downstream_sre(repo_key, ident):
            _mark(repo_key, pr_num, ident, _PENDING, "downstream_sre_pending")
            result["skipped"].append(ident)
            log.info(f"pr auto-close: defer close repo={repo_key} issue=#{ident} "
                     f"reason=downstream_sre_pending")
            continue
        try:
            resp = client.close_issue(ident)
        except Exception as e:
            log.warning(f"pr auto-close: close failed {repo_key} issue=#{ident}: {e}")
            _mark(repo_key, pr_num, ident, _FAILED, "close_exception")
            result["failed"].append(ident)
            continue
        if isinstance(resp, dict) and "error" not in resp:
            _mark(repo_key, pr_num, ident, _CLOSED, "merged")
            result["closed"].append(ident)
        else:
            log.warning(f"pr auto-close: close rejected {repo_key} issue=#{ident} → {resp}")
            _mark(repo_key, pr_num, ident, _FAILED, "close_rejected")
            result["failed"].append(ident)
    log.info(f"pr auto-close: pr=#{pr_num} repo={repo_key} result={result}")
    return result



_REASON_FOLDED = "folded_merged"
_FOLD_SOURCE_MERGE = "merge_event"
_FOLD_SOURCE_CODING = "coding_report"
_FOLD_TABLE = "grape_t_folded_terminal"
_NOTIFIED = "notified"
_FOLD_ACTIVE_STATUSES = (_PENDING, _CLOSING, _NOTIFIED, _CLOSED)
_FOLD_MUTABLE_STATUSES = ("active", "processing")
_FOLD_BLOCKED_STAGES = ("done", "pending_review", "cancelled", "awaiting_input")
_FOLD_LOCAL_SCAN_LIMIT = 200

_FOLDED_INTO_RE = re.compile(r"folded-into[ \t]*:[ \t]*#?(\d+)", re.IGNORECASE)
_FOLDED_IN_RE = re.compile(
    r"folded-in[ \t]*:[ \t]*([#\d][#\d,， \t]*)", re.IGNORECASE)
_FOLD_TERMINAL_RE = re.compile(r"已折叠终结|folded[_ -]?terminal", re.IGNORECASE)
_FOLD_REPORT_PR_RE = re.compile(
    r"(?:已折叠终结|folded[_ -]?terminal)([^0-9#\n]{0,24}?)"
    r"(?:(?:折叠)?承载\s*PR|carrier[_ -]?pr|folded-into)\s*[:：]?\s*#?(\d+)",
    re.IGNORECASE)
_FOLD_NEGATION_RE = re.compile(
    r"(未|不是|没有|not\b|no\b|尚未|未曾|未命中|未终结|未合入|未关闭|"
    r"保持打开|pending\b|open\b)", re.IGNORECASE)
_FOLD_REPORT_STRUCTURED_KEYS = ("folded_terminal_pr", "folded_into_pr", "carrier_pr")


def _strip_num(value) -> str:
    text = str(value or "").strip().lstrip("#")
    return text if text.isdigit() and text != "0" else ""


def parse_folded_into(text) -> set:
    return {m.group(1) for m in _FOLDED_INTO_RE.finditer(str(text or ""))}


def parse_folded_in(text) -> set:
    out: set = set()
    for match in _FOLDED_IN_RE.finditer(str(text or "")):
        for num in re.findall(r"\d+", match.group(1)):
            if _strip_num(num):
                out.add(num)
    return out


def parse_fold_terminal_report(text, structured: dict | None = None) -> str:
    structured = structured if isinstance(structured, dict) else {}
    for key in _FOLD_REPORT_STRUCTURED_KEYS:
        num = _strip_num(structured.get(key))
        if num:
            return num
    text = str(text or "")
    if not _FOLD_TERMINAL_RE.search(text):
        return ""
    match = _FOLD_REPORT_PR_RE.search(text)
    if match and not _FOLD_NEGATION_RE.search(match.group(1) or ""):
        return match.group(2)
    return ""


def _fold_marker_row(repo_key: str, issue_number, carrier_pr=None) -> dict:
    num = native_issue_number(issue_number)
    if not repo_key or not str(num or "").strip():
        return {}
    if carrier_pr is not None:
        carrier = _strip_num(carrier_pr)
        if not carrier:
            return {}
    else:
        carrier = ""
    ph = ",".join("?" for _ in _FOLD_ACTIVE_STATUSES)
    sql = ("SELECT issue_number, carrier_pr, source, status, updated_at "
           f"FROM {_FOLD_TABLE} "
           f"WHERE repo_key=? AND issue_number=? AND status IN ({ph}) ")
    params = [repo_key, str(num), *_FOLD_ACTIVE_STATUSES]
    if carrier:
        sql += "AND carrier_pr=? "
        params.append(int(carrier))
    sql += "ORDER BY updated_at DESC LIMIT 1"
    try:
        with db_lock:
            row = db.cursor().execute(sql, tuple(params)).fetchone()
        if not row:
            return {}
        return {"issue_number": str(row[0]), "carrier_pr": str(row[1] or ""),
                "source": row[2] or "", "status": row[3] or "",
                "updated_at": row[4] or ""}
    except Exception as e:
        log.warning(f"fold-terminal: read marker failed {repo_key}/#{num}: {e}")
        return {}


def _fold_status(repo_key: str, carrier_pr, issue_number) -> str:
    carrier = _strip_num(carrier_pr)
    num = native_issue_number(issue_number)
    if not repo_key or not carrier or not str(num or "").strip():
        return ""
    try:
        with db_lock:
            row = db.cursor().execute(
                f"SELECT status FROM {_FOLD_TABLE} "
                "WHERE repo_key=? AND carrier_pr=? AND issue_number=?",
                (repo_key, int(carrier), str(num))).fetchone()
        return (row[0] or "") if row else ""
    except Exception as e:
        log.warning(f"fold-terminal: read status failed {repo_key}/#{num} "
                    f"PR#{carrier}: {e}")
        return ""


def is_fold_terminal(repo_key: str, issue_number) -> bool:
    return bool(_fold_marker_row(repo_key, issue_number))


def get_fold_terminal(repo_key: str, issue_number) -> dict:
    return _fold_marker_row(repo_key, issue_number)


def check_fold_terminal(repo_key: str, issue_number, agent_name: str = "",
                        detail_prefix: str = "") -> dict:
    marker = _fold_marker_row(repo_key, issue_number)
    if not marker:
        return {}
    try:
        from src.api.a2a_dispatch_guard import record_skip
        _prefix = f"{detail_prefix} " if detail_prefix else ""
        record_skip(
            repo_key, native_issue_number(issue_number), agent_name or "",
            "folded_terminal",
            detail=(f"{_prefix}target={agent_name or ''} "
                    f"carrier_pr={marker.get('carrier_pr', '')}"))
    except Exception as e:
        log.warning(f"fold-terminal: record skip failed {repo_key}/#{issue_number}: {e}")
    return marker


def fold_terminal_skip_result(marker: dict, agent_name: str = "", seq=0,
                               status: str = "skipped",
                               extra: dict | None = None) -> dict:
    carrier = str((marker or {}).get("carrier_pr") or "")
    out = {"status": status, "seq": int(seq or 0), "agent": agent_name,
           "skipped": "folded_terminal", "queued": False,
           "reason": f"folded_terminal:{carrier}", "carrier_pr": carrier}
    if extra:
        out.update(extra)
    return out


def _issue_row(repo_key: str, issue_number) -> dict:
    num = native_issue_number(issue_number)
    if not repo_key or not str(num or "").strip():
        return {}
    try:
        with db_lock:
            row = db.cursor().execute(
                "SELECT status, stage, task_description, completed_reason FROM issue "
                "WHERE repo_key=? AND issue_number=?", (repo_key, num)).fetchone()
        if not row:
            return {}
        return {"status": (row[0] or "").strip(), "stage": (row[1] or "").strip(),
                "task_description": row[2] or "",
                "completed_reason": (row[3] or "").strip()}
    except Exception as e:
        log.warning(f"fold-terminal: read issue {repo_key}/#{num} failed: {e}")
        return {}


def _issue_exists(repo_key: str, issue_number) -> bool:
    return bool(_issue_row(repo_key, issue_number))


def _fold_mutable(row: dict) -> bool:
    return ((row or {}).get("status") in _FOLD_MUTABLE_STATUSES
            and (row or {}).get("stage") not in _FOLD_BLOCKED_STAGES)


def _local_folded_candidates(repo_key: str, carrier_pr: str,
                             candidates=None) -> set:
    found: set = set()
    carrier = _strip_num(carrier_pr)
    if not carrier:
        return found
    try:
        with db_lock:
            rows = db.cursor().execute(
                "SELECT issue_number, task_description FROM issue "
                "WHERE repo_key=? AND status IN ('active','processing') "
                "AND LOWER(task_description) LIKE '%folded-into%' "
                "ORDER BY issue_number LIMIT ?",
                (repo_key, _FOLD_LOCAL_SCAN_LIMIT)).fetchall() or []
    except Exception as e:
        log.warning(f"fold-terminal: local candidate scan failed {repo_key}: {e}")
        rows = []
    if len(rows) >= _FOLD_LOCAL_SCAN_LIMIT:
        log.warning(f"fold-terminal: local folded-into candidates hit scan limit "
                    f"{_FOLD_LOCAL_SCAN_LIMIT} for {repo_key}; later rows may be missed")
    for row in rows:
        if carrier in parse_folded_into(row[1]):
            num = _strip_num(native_issue_number(row[0]))
            if num:
                found.add(num)
    for num in candidates or []:
        num = _strip_num(native_issue_number(num))
        if not num:
            continue
        row = _issue_row(repo_key, num)
        if carrier in parse_folded_into(row.get("task_description")):
            found.add(num)
    return found


def _carrier_fold_issues(repo_key: str, carrier_pr: str) -> set:
    carrier = _strip_num(carrier_pr)
    if not repo_key or not carrier:
        return set()
    try:
        with db_lock:
            rows = db.cursor().execute(
                f"SELECT issue_number FROM {_FOLD_TABLE} "
                "WHERE repo_key=? AND carrier_pr=? AND status<>?",
                (repo_key, int(carrier), _CLOSED)).fetchall() or []
        return {_strip_num(r[0]) for r in rows if _strip_num(r[0])}
    except Exception as e:
        log.warning(f"fold-terminal: list carrier issues failed {repo_key} "
                    f"PR#{carrier}: {e}")
        return set()


def resolve_folded_issues(repo_key: str, carrier_pr: str, pr_text: str = "",
                          candidates=None, local_candidates=None) -> list[int]:
    carrier = _strip_num(carrier_pr)
    if not carrier:
        return []
    found = set(parse_folded_in(pr_text))
    if local_candidates is None:
        found |= _local_folded_candidates(repo_key, carrier, candidates)
    else:
        found |= set(local_candidates or ())
    marker_issues = _carrier_fold_issues(repo_key, carrier)
    out: list[int] = []
    for num in found:
        row = _issue_row(repo_key, num)
        if row and (row.get("status") in _FOLD_MUTABLE_STATUSES
                    or num in marker_issues):
            out.append(int(num))
    return sorted(out)


def _mark_fold(repo_key: str, carrier_pr: str, issue_number, status: str,
               source: str = "") -> bool:
    carrier = _strip_num(carrier_pr)
    num = native_issue_number(issue_number)
    if not repo_key or not carrier or not str(num or "").strip():
        return False
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                f"UPDATE {_FOLD_TABLE} SET status=?, source=?, updated_at=? "
                "WHERE repo_key=? AND carrier_pr=? AND issue_number=?",
                (status, source, _now(), repo_key, int(carrier), str(num)))
            db.commit()
        return True
    except Exception as e:
        log.warning(f"fold-terminal: mark {status} failed {repo_key}/#{num} "
                    f"PR#{carrier}: {e}")
        return False


def _audit_fold(repo_key: str, issue_number, carrier_pr: str, source: str,
                *, transition: str, status_from: str, status_to: str,
                outcome: str = "ok") -> None:
    try:
        from src.domains.mgmt.public import log_audit
        log_audit("folded_issue_finalize", detail={
            "repo_key": repo_key or "",
            "issue_number": str(issue_number or ""),
            "carrier_pr": _strip_num(carrier_pr),
            "source": source or "",
            "status": transition or "",
            "status_from": status_from or "",
            "status_to": status_to or "",
            "outcome": outcome or "ok",
        })
    except Exception as e:
        log.warning(f"fold-terminal: audit {status_to} failed "
                    f"{repo_key}/#{issue_number} PR#{carrier_pr}: {e}")


def _claim_fold(repo_key: str, carrier_pr: str, issue_number, source: str) -> bool:
    carrier = _strip_num(carrier_pr)
    num = native_issue_number(issue_number)
    if not repo_key or not carrier or not str(num or "").strip():
        return False
    now = _now()
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                f"INSERT OR IGNORE INTO {_FOLD_TABLE} "
                "(repo_key, carrier_pr, issue_number, status, source, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (repo_key, int(carrier), str(num), _PENDING, source, now, now))
            c.execute(
                f"UPDATE {_FOLD_TABLE} SET status=?, source=?, updated_at=? "
                "WHERE repo_key=? AND carrier_pr=? AND issue_number=? AND ("
                "status IN (?, ?) OR (status=? AND updated_at<?))",
                (_CLOSING, source, now, repo_key, int(carrier), str(num),
                 _PENDING, _FAILED, _CLOSING, _stale_closing_before()))
            claimed = c.rowcount == 1
            db.commit()
        return claimed
    except Exception as e:
        log.warning(f"fold-terminal: claim {repo_key}/#{num} PR#{carrier} failed: {e}")
        return False


def _delete_fold_marker(repo_key: str, carrier_pr: str, issue_number) -> bool:
    carrier = _strip_num(carrier_pr)
    num = native_issue_number(issue_number)
    if not repo_key or not carrier or not str(num or "").strip():
        return False
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                f"DELETE FROM {_FOLD_TABLE} "
                "WHERE repo_key=? AND carrier_pr=? AND issue_number=?",
                (repo_key, int(carrier), str(num)))
            db.commit()
        return True
    except Exception as e:
        log.warning(f"fold-terminal: delete marker {repo_key}/#{num} "
                    f"PR#{carrier} failed: {e}")
        return False


def _fold_terminal_comment(client, issue_number, carrier_pr: str) -> bool:
    body = (f"[Issue Agent] 本 Issue 已折叠终结：承载 PR #{carrier_pr} 已合入，"
            f"按 `folded-into:{carrier_pr}` 关联自动关闭；后续 A2A 派单将被抑制。")
    try:
        resp = client.post_issue_comment(int(native_issue_number(issue_number)), body)
        return isinstance(resp, dict) and "error" not in resp
    except Exception as e:
        log.warning(f"fold-terminal: comment #{issue_number} failed: {e}")
        return False


def _close_vcs_issue(client, issue_number) -> bool:
    try:
        if client.get_issue_state(int(native_issue_number(issue_number))) == "closed":
            return True
        client.close_issue(int(native_issue_number(issue_number)))
        return True
    except Exception as e:
        log.warning(f"fold-terminal: close VCS issue #{issue_number} failed: {e}")
        return False


def finalize_folded_issue(repo_key: str, issue_number, carrier_pr: str,
                          source: str = _FOLD_SOURCE_MERGE, client=None,
                          dry_run: bool | None = None) -> dict:
    num = _strip_num(native_issue_number(issue_number))
    carrier = _strip_num(carrier_pr)
    out: dict = {"issue_number": num, "carrier_pr": carrier}
    if not repo_key or not num or not carrier:
        out["status"] = "noop:invalid"
        return out
    status_now = _fold_status(repo_key, carrier, num)
    if status_now == _CLOSED:
        out["status"] = "noop:already_terminal"
        return out
    _dry = str(os.environ.get("GRAPE_FOLD_TERMINAL_DRY_RUN", "0")).strip().lower() in (
        "1", "true", "yes", "on") if dry_run is None else bool(dry_run)
    if _dry:
        log.info(f"fold-terminal DRY-RUN: would finalize {repo_key}/#{num} "
                 f"by PR #{carrier} (source={source})")
        out["status"] = "dry_run"
        return out
    row = _issue_row(repo_key, num)
    if not row:
        out["status"] = "noop:issue_not_found"
        return out
    local_done = (row.get("status") == "completed"
                  and row.get("completed_reason") == _REASON_FOLDED)
    if client is None:
        client = _client_for(repo_key)
    if client is None:
        log.warning(f"fold-terminal: no VCS client for {repo_key}/#{num}, defer finalize")
        out["status"] = "skipped:no_client"
        return out
    if status_now != _NOTIFIED:
        if status_now == "" and not local_done and not _fold_mutable(row):
            out["status"] = "noop:not_mutable"
            return out
        if not _claim_fold(repo_key, carrier, num, source):
            out["status"] = "noop:in_progress"
            return out
        if not local_done:
            if not _fold_mutable(row):
                _delete_fold_marker(repo_key, carrier, num)
                log.info(f"fold-terminal: skip {repo_key}/#{num} PR#{carrier} "
                         f"(status={row.get('status')}, stage={row.get('stage')}): "
                         f"not mutable")
                out["status"] = "noop:not_mutable"
                return out
            try:
                from src.domains.runtime.issues_center import confirm_issue_done
                affected = confirm_issue_done(
                    repo_key, num, confirmed_by=_REASON_FOLDED,
                    completed_reason=_REASON_FOLDED, stage_agent="issue")
            except Exception as e:
                log.warning(f"fold-terminal: confirm issue done {repo_key}/#{num} "
                            f"failed: {e}")
                affected = 0
            if affected <= 0:
                _mark_fold(repo_key, carrier, num, _FAILED, source)
                _audit_fold(repo_key, num, carrier, source, transition="failed",
                            status_from=row.get("status") or "",
                            status_to=_FAILED, outcome="failed")
                log.warning(f"fold-terminal: state update failed {repo_key}/#{num} "
                            f"PR#{carrier}, marker left retryable")
                out["status"] = "noop:state_update_failed"
                return out
            _audit_fold(repo_key, num, carrier, source, transition="completed",
                        status_from=row.get("status") or "",
                        status_to="completed")
        if not _fold_terminal_comment(client, num, carrier):
            _mark_fold(repo_key, carrier, num, _FAILED, source)
            _audit_fold(repo_key, num, carrier, source, transition="failed",
                        status_from="completed", status_to=_FAILED,
                        outcome="partial")
            out["status"] = "partial:comment_failed"
            return out
        _mark_fold(repo_key, carrier, num, _NOTIFIED, source)
    if not _close_vcs_issue(client, num):
        _audit_fold(repo_key, num, carrier, source, transition=_NOTIFIED,
                    status_from=_NOTIFIED, status_to=_NOTIFIED,
                    outcome="partial")
        out["status"] = "partial:close_failed"
        return out
    if _mark_fold(repo_key, carrier, num, _CLOSED, source):
        _audit_fold(repo_key, num, carrier, source, transition="done",
                    status_from=_NOTIFIED, status_to=_CLOSED)
    log.info(f"fold-terminal: finalized {repo_key}/#{num} by PR #{carrier} "
             f"(source={source})")
    out["status"] = "done"
    return out


def _pr_merged(pr) -> bool:
    try:
        from src.api.a2a_dispatch_idempotency import _pr_lifecycle_state
        return _pr_lifecycle_state(pr) == "merged"
    except Exception:
        if not isinstance(pr, dict) or "error" in pr:
            return False
        if pr.get("merged") is True or pr.get("merged_at"):
            return True
        return str(pr.get("state") or "").strip().lower() in ("merged", "merge")


def _pr_body(pr) -> str:
    if not isinstance(pr, dict):
        return ""
    for key in ("body", "description", "content"):
        value = pr.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def finalize_folded_on_merge(repo_key: str, carrier_pr, client=None,
                             pr_text: str = "", dry_run: bool | None = None) -> dict:
    carrier = _strip_num(carrier_pr)
    if not carrier:
        return {"status": "skipped:no_pr", "finalized": []}
    local_candidates = (_local_folded_candidates(repo_key, carrier)
                        | _carrier_fold_issues(repo_key, carrier))
    if not local_candidates and pr_text and not parse_folded_in(pr_text):
        return {"status": "skipped:no_candidates", "finalized": []}
    if client is None:
        client = _client_for(repo_key)
    if client is None:
        log.warning(f"fold-terminal: no VCS client for {repo_key}, cannot verify "
                    f"PR #{carrier}; skip finalize")
        return {"status": "skipped:no_client", "finalized": []}
    try:
        pr = client.get_pr(int(carrier))
    except Exception as e:
        log.warning(f"fold-terminal: get PR #{carrier} failed for {repo_key}: {e}")
        return {"status": "skipped:pr_fetch_failed", "finalized": []}
    if not _pr_merged(pr):
        log.info(f"fold-terminal: PR #{carrier} not confirmed merged, skip {repo_key}")
        return {"status": "skipped:not_merged", "finalized": []}
    issues = resolve_folded_issues(repo_key, carrier,
                                   pr_text or _pr_body(pr),
                                   local_candidates=local_candidates)
    finalized = [finalize_folded_issue(repo_key, num, carrier,
                                       source=_FOLD_SOURCE_MERGE, client=client,
                                       dry_run=dry_run)
                 for num in issues]
    log.info(f"fold-terminal: merged PR #{carrier} repo={repo_key} "
             f"folded_issues={issues} results={[r.get('status') for r in finalized]}")
    return {"status": "ok", "carrier_pr": carrier, "folded_issues": issues,
            "finalized": finalized}


def consume_coding_fold_report(repo_key: str, issue_id, result_text: str,
                               structured: dict | None = None, client=None,
                               dry_run: bool | None = None) -> dict:
    num = _strip_num(native_issue_number(issue_id))
    carrier = parse_fold_terminal_report(result_text, structured)
    if not num or not carrier:
        return {"status": "skipped:no_report"}
    if not _issue_exists(repo_key, num):
        log.info(f"fold-terminal: coding report ignored, issue not found "
                 f"{repo_key}/#{num}")
        return {"status": "skipped:issue_not_found", "issue_number": num,
                "carrier_pr": carrier}
    if client is None:
        client = _client_for(repo_key)
    confirmed = False
    if client is not None:
        try:
            confirmed = _pr_merged(client.get_pr(int(carrier)))
        except Exception as e:
            log.warning(f"fold-terminal: verify PR #{carrier} for coding report "
                        f"failed: {e}")
    if not confirmed:
        try:
            from src.api.a2a_dispatch_guard import record_skip
            record_skip(repo_key, num, "coding", "folded_report_unverified",
                        detail=f"carrier_pr={carrier} merged not confirmed")
        except Exception as e:
            log.warning(f"fold-terminal: record unverified report skip failed: {e}")
        return {"status": "skipped:not_merged", "issue_number": num,
                "carrier_pr": carrier}
    res = finalize_folded_issue(repo_key, num, carrier,
                                source=_FOLD_SOURCE_CODING, client=client,
                                dry_run=dry_run)
    log.info(f"fold-terminal: coding report consumed {repo_key}/#{num} "
             f"PR#{carrier} -> {res.get('status')}")
    return res
