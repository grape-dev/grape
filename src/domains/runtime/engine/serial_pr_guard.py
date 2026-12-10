"""Issue #6274 问题 3：coding 同段在途 PR 阻塞判定 + 可配超时解除串行的纯逻辑层。

职责边界（只做判定，不碰 DB / 网络 / 告警发送）：

- 读取两个可配开关：
  - ``GRAPE_SERIAL_PR_BLOCK_HOURS``：在途 PR 超过该小时数判为阻塞（默认 4）；
  - ``GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT``：开启后超时不再判阻塞（超时解除串行，
    后序 issue 允许先建 PR；默认关闭 = 保持现状）。
- ``evaluate_serial_pr_blocks`` 把「PR 生命周期末态」与「后序 issue 等待态」折算成
  每仓库阻塞统计：
  - 末态为 ``opened`` 且已持续超过阈值 → 计为一条阻塞（release 开启时不计）；
  - 后序 coding issue 超过阈值仍未建 PR → 计为一条阻塞（release 开启时不计）。
  二者是同段串行阻塞的两个面：前者是「前序 PR 卡 review」，后者是「后序 issue 永久空等」。

数据来源由运行域 public 负责（events 表 PR 生命周期事件 + coding 派发事件），本模块
保持零依赖、可单测（不 import 任何域模块）。
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

DEFAULT_BLOCK_HOURS = 4.0
#: 维度存在期（天）。必须显著长于阻塞阈值：超期后维度消失会让已 firing 告警误 resolved。
#: Issue #6274 复审：原 7 天会让「打开超 7 天的最顽固 PR」掉出窗口，收敛为 30 天。
DEFAULT_PRESENCE_DAYS = 30.0
#: 单轮 events 扫描上界（有界扫描，防 db_lock 长扫）。
DEFAULT_SCAN_LIMIT = 20000

#: 生命周期末态里视为「仍在途」的事件类型（其余 = 已合入/已关闭）。
_OPEN_STATE = "opened"
_TRUTHY = {"1", "true", "yes", "on"}

#: 阻塞原因（告警明细用，禁止散落硬编码字符串）。
REASON_PR_PENDING_REVIEW = "pr_pending_review"   # 前序 PR opened 超阈值未合入
REASON_ISSUE_NO_PR = "issue_no_pr"               # 后序 issue 超阈值仍未建 PR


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
    """判为阻塞所需的在途小时数（默认 4h）。"""
    return _env_float("GRAPE_SERIAL_PR_BLOCK_HOURS", DEFAULT_BLOCK_HOURS)


def serial_pr_block_threshold_seconds() -> float:
    return serial_pr_block_hours() * 3600.0


def serial_pr_release_on_timeout() -> bool:
    """超时解除串行开关（默认关闭）。"""
    return (os.environ.get("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT") or "").strip().lower() in _TRUTHY


def serial_pr_presence_days() -> float:
    """指标维度存在期（天）：比阻塞阈值长，保证恢复后能走 resolved 分支。"""
    return _env_float("GRAPE_SERIAL_PR_PRESENCE_DAYS", DEFAULT_PRESENCE_DAYS)


def serial_pr_presence_seconds() -> float:
    return serial_pr_presence_days() * 86400.0


def serial_pr_scan_limit() -> int:
    """单轮 events 扫描上界（有界扫描，防 db_lock 长扫）。"""
    raw = (os.environ.get("GRAPE_SERIAL_PR_SCAN_LIMIT") or "").strip()
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_SCAN_LIMIT
    return val if val > 0 else DEFAULT_SCAN_LIMIT


def parse_event_ts(raw) -> float | None:
    """把 events.created_at 解析成 epoch 秒；无法解析返回 None。

    兼容 SQLite ``datetime('now')`` 的无时区 ``YYYY-MM-DD HH:MM:SS``（按 UTC）
    与显式 ISO（含 ``Z`` / offset）。
    """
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
    """Issue 号归一到纯数字串（接受 ``#123`` / ``123`` / ``feat/issue-123``）；无法归一返回空串。"""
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


def serial_pr_creation_allowed(blocked_count: int, release_enabled: bool) -> bool:
    """建 PR 放行判定的纯逻辑：无阻塞或开启超时解除串行即放行。"""
    return bool(release_enabled) or int(blocked_count or 0) <= 0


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
                              waiting_issues=None) -> dict:
    """把 PR 生命周期与后序 issue 等待态折算成每仓库阻塞统计。

    Args:
        lifecycle: 可迭代 ``(repo_key, pr_number, latest_event_type, opened_ts[, issue_id])``。
            ``latest_event_type`` 是该 PR 在窗口内的最新 PR 生命周期事件类型；
            ``opened_ts`` 是该 PR 首次 ``pull_request_opened`` 的 epoch 秒（未知为 None）；
            ``issue_id`` 是关联 Issue 号（可能为空）。
        now_ts: 当前 epoch 秒。
        threshold_sec: 阻塞阈值（秒）。
        release_enabled: 超时解除串行开关；开启后超阈值不再计为阻塞。
        waiting_issues: 可迭代 ``(repo_key, issue_id, waiting_since_ts)``——已派发 coding
            但超过阈值仍未建 PR 的后序 issue。

    Returns:
        ``{repo_key: {"serial_pr_blocked": n, "pr_numbers": [...], "oldest_pr": pr,
        "max_age_hours": h, "blocked_items": [{issue_id, pr_number, reason, age_hours}]}}``。
        窗口内出现过生命周期事件或等待 issue 的仓库都会出现在结果中（即使当前阻塞数为 0），
        以支持告警 resolved 收口。
    """
    out: dict = {}
    blocked_issue_refs: set = set()
    threshold = float(threshold_sec)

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
            continue  # 该 issue 的 PR 已按前序 PR 计入，避免同一条阻塞双计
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