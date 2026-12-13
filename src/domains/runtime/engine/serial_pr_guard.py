from __future__ import annotations

import os
from datetime import datetime, timezone

DEFAULT_BLOCK_HOURS = 4.0
#: 维度存在期（天）。必须显著长于阻塞阈值：超期后维度消失会让已 firing 告警误 resolved。
#: Issue #6274 复审：原 7 天会让「打开超 7 天的最顽固 PR」掉出窗口，收敛为 30 天。
DEFAULT_PRESENCE_DAYS = 30.0
#: 人工放行记录的有效期（天，Issue #6704）。超期后该 PR 仍 opened 超阈值会重新计阻塞，
#: 防止「放行一次、永久豁免」的口径漂移；与维度存在期同值，环境变量可覆盖。
DEFAULT_RELEASE_TTL_DAYS = 30.0
#: 单轮 events 扫描上界（有界扫描，防 db_lock 长扫）。
DEFAULT_SCAN_LIMIT = 20000

#: 生命周期末态里视为「仍在途」的事件类型（其余 = 已合入/已关闭）。
_OPEN_STATE = "opened"
_TRUTHY = {"1", "true", "yes", "on"}

#: 阻塞原因（告警明细用，禁止散落硬编码字符串）。
REASON_PR_PENDING_REVIEW = "pr_pending_review"
REASON_ISSUE_NO_PR = "issue_no_pr"


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    return val if val >= 0 else default


def serial_pr_block_hours() -> float:
    return _env_float("GRAPE_SERIAL_PR_BLOCK_HOURS", DEFAULT_BLOCK_HOURS)


def serial_pr_block_threshold_seconds() -> float:
    return serial_pr_block_hours() * 3600.0


def serial_pr_release_on_timeout() -> bool:
    return (os.environ.get("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT") or "").strip().lower() in _TRUTHY


def serial_pr_presence_days() -> float:
    return _env_float("GRAPE_SERIAL_PR_PRESENCE_DAYS", DEFAULT_PRESENCE_DAYS)


def serial_pr_presence_seconds() -> float:
    return serial_pr_presence_days() * 86400.0


def serial_pr_release_ttl_days() -> float:
    return _env_float("GRAPE_SERIAL_PR_RELEASE_TTL_DAYS", DEFAULT_RELEASE_TTL_DAYS)


def serial_pr_release_ttl_seconds() -> float:
    return serial_pr_release_ttl_days() * 86400.0


def serial_pr_scan_limit() -> int:
    raw = (os.environ.get("GRAPE_SERIAL_PR_SCAN_LIMIT") or "").strip()
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_SCAN_LIMIT
    return val if val > 0 else DEFAULT_SCAN_LIMIT


def parse_event_ts(raw) -> float | None:
    s = str(raw or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _to_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _normalize_issue(value) -> str:
    s = str(value or "").strip()
    if not s:
        return ""
    if "#" in s:
        s = s.rsplit("#", 1)[-1]
    if "issue-" in s.lower():
        s = s.lower().rsplit("issue-", 1)[-1]
    digits = ""
    for ch in s:
        if ch.isdigit():
            digits += ch
        elif digits:
            break
    return digits


def _empty_repo_metric() -> dict:
    return {
        "serial_pr_blocked": 0,
        "pr_numbers": [],
        "oldest_pr": 0,
        "max_age_hours": 0.0,
        # 告警明细：每条阻塞含 issue 号 / PR 号 / 原因 / 阻塞时长（Spec 要求）。
        "blocked_items": [],
    }


def _append_blocked(m: dict, issue_id: str, pr_number, reason: str, age_hours: float) -> None:
    m["serial_pr_blocked"] += 1
    m["blocked_items"].append({
        "issue_id": issue_id or "",
        "pr_number": _to_int(pr_number) if pr_number else 0,
        "reason": reason,
        "age_hours": age_hours,
    })


def evaluate_serial_pr_blocks(lifecycle, now_ts: float, threshold_sec: float,
                              release_enabled: bool = False,
                              waiting_issues=None, released=None) -> dict:
    out: dict = {}
    blocked_issue_refs: set = set()
    threshold = float(threshold_sec)
    # 人工放行集合（Issue #6704）：TTL 内的 (repo, pr_number) 不计阻塞、不阻塞后序建 PR。
    _released = released or set()

    for row in list(lifecycle or []):
        if not isinstance(row, (list, tuple)) or len(row) < 4:
            continue
        repo = str(row[0] or "").strip()
        if not repo:
            continue
        m = out.setdefault(repo, _empty_repo_metric())
        if release_enabled:
            continue
        pr_number, latest_type, opened_ts = row[1], row[2], row[3]
        issue_id = str(row[4]).strip() if len(row) > 4 and row[4] else ""
        if str(latest_type or "").strip().lower() != _OPEN_STATE:
            continue
        if opened_ts is None:
            continue
        if (repo, _to_int(pr_number)) in _released:
            continue
        age = float(now_ts) - float(opened_ts)
        if age < threshold:
            continue
        age_hours = round(age / 3600.0, 2)
        _append_blocked(m, issue_id, pr_number, REASON_PR_PENDING_REVIEW, age_hours)
        if issue_id:
            blocked_issue_refs.add((repo, _normalize_issue(issue_id)))
        pr_num = _to_int(pr_number)
        m["pr_numbers"].append(pr_num)
        if age_hours > m["max_age_hours"]:
            m["max_age_hours"] = age_hours
            m["oldest_pr"] = pr_num

    for row in list(waiting_issues or []):
        if not isinstance(row, (list, tuple)) or len(row) < 3:
            continue
        repo = str(row[0] or "").strip()
        issue_id = str(row[1] or "").strip()
        if not repo or not issue_id:
            continue
        m = out.setdefault(repo, _empty_repo_metric())
        if release_enabled:
            continue
        if (repo, _normalize_issue(issue_id)) in blocked_issue_refs:
            continue
        since_ts = row[2]
        if since_ts is None:
            continue
        age = float(now_ts) - float(since_ts)
        if age < threshold:
            continue
        _append_blocked(m, issue_id, 0, REASON_ISSUE_NO_PR, round(age / 3600.0, 2))

    for m in out.values():
        m["pr_numbers"] = sorted(m["pr_numbers"])
    return out