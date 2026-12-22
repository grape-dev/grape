# -*- coding: utf-8 -*-
"""Issue-sync 生命周期交棒幂等锚（Issue #7007）。

本模块提供与评论载体无关的端到端去重键 ``issue-sync:{repo_key}:{pr}:{issue}``。
键落在既有 A2A 派发指纹台账（``grape_t_a2a_dispatch_fingerprint``），复用其
``UNIQUE(repo_key, fingerprint)`` 原子占位、终态回收与窗口语义，不新增载体：

- 同一键在 TTL 内重复交办 → ``issue_sync_already_handed_off``，不产生新事件；
- 绑定的派发事件进入 failed/cancelled/timeout → 允许重派；
- ``force=true`` 跳过本门禁，由调用方显式重派，绑定时刷新为最新事件；
- 占位后进程中断（``event_seq`` 仍为 0）→ 超过 claim 超时自动回收，不长期阻塞。

锚只认 payload 的显式标记（``handoff_kind`` = ``issue-sync``、
``issue_sync``、``issue_sync_key``）；普通交办不进入本门禁，避免与既有
issue/coding/qa 派发语义互相干扰。
"""
from __future__ import annotations

import hashlib
import os

from src.kernel.config import log

ISSUE_SYNC_ANCHOR_MARKER = "issue-sync"
ISSUE_SYNC_ANCHOR_DUPLICATE_REASON = "issue_sync_already_handed_off"

# TTL 是「同一 PR 只交棒一次」的窗口：30 天覆盖月度对账周期，同时给「键堆积
# 导致长期不可重派」留出人工 force / 自然过期两条恢复路径。
_DEFAULT_TTL_SECONDS = 30 * 24 * 3600
_MIN_TTL_SECONDS = 60
_MAX_TTL_SECONDS = 90 * 24 * 3600

# 占位（event_seq=0）到绑定事件之间的崩溃窗口。超过该时长仍未绑定即视为
# 上一次派发未落库，允许回收重派，而不是让空占位挡住 TTL。
_CLAIM_TIMEOUT_SECONDS = 300

_MARKER_KEYS = ("handoff_kind",)
_MARKER_VALUES = (ISSUE_SYNC_ANCHOR_MARKER, "issue_sync")


def issue_sync_anchor_ttl_seconds() -> int:
    """幂等键 TTL（秒）；非法/越界值回落默认并告警，不静默。"""
    raw = str(os.environ.get("A2A_ISSUE_SYNC_ANCHOR_TTL_SECONDS") or "").strip()
    if not raw:
        return _DEFAULT_TTL_SECONDS
    try:
        val = int(raw)
    except ValueError:
        log.warning(f"issue-sync anchor: invalid A2A_ISSUE_SYNC_ANCHOR_TTL_SECONDS "
                    f"{raw!r}, fallback to {_DEFAULT_TTL_SECONDS}")
        return _DEFAULT_TTL_SECONDS
    if val < _MIN_TTL_SECONDS or val > _MAX_TTL_SECONDS:
        clamped = max(_MIN_TTL_SECONDS, min(_MAX_TTL_SECONDS, val))
        log.warning(f"issue-sync anchor: TTL {val}s out of range, clamped to {clamped}s")
        return clamped
    return val


def _normalize_number(value) -> str:
    return str(value or "").strip().lstrip("#").strip()


def issue_sync_anchor_key(repo_key: str, pr_number, issue_number) -> str:
    """规范键：``issue-sync:{repo_key}:{pr}:{issue}``（对外可读、可审计）。"""
    return (f"{ISSUE_SYNC_ANCHOR_MARKER}:{repo_key}:"
            f"{_normalize_number(pr_number)}:{_normalize_number(issue_number)}")


def _marker_requested(payload) -> bool:
    if not isinstance(payload, dict):
        return False
    for key in _MARKER_KEYS:
        value = str(payload.get(key) or "").strip().lower()
        if value in _MARKER_VALUES:
            return True
    raw = payload.get("issue_sync")
    if raw is True:
        return True
    if isinstance(raw, dict):
        return bool(raw.get("enabled", True))
    if isinstance(raw, str):
        return raw.strip().lower() in _MARKER_VALUES
    return False


def resolve_issue_sync_anchor(payload, repo_key: str, pr_number,
                              issue_number) -> dict | None:
    """从 payload 解析生命周期锚；未显式声明 / 缺 PR 或 Issue → ``None``。

    显式 ``issue_sync_key`` 原样作为可读键，台账列只存其摘要（长度安全）；
    否则按 ``(repo, pr, issue)`` 派生，确保调用方不拼键也不会漂移。
    """
    if not isinstance(payload, dict):
        return None
    explicit = str(payload.get("issue_sync_key") or "").strip()
    if not explicit and not _marker_requested(payload):
        return None
    pr = _normalize_number(pr_number)
    issue = _normalize_number(issue_number)
    if not (pr and issue):
        log.warning(f"issue-sync anchor: marker present but pr/issue missing "
                    f"(repo={repo_key} pr={pr or '-'} issue={issue or '-'}), "
                    f"falling back to comment/local ledger")
        return None
    if explicit:
        key = explicit[:200]
        fingerprint = "issuesync:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:40]
    else:
        key = issue_sync_anchor_key(repo_key, pr, issue)
        fingerprint = f"issuesync:{pr}:{issue}"
    return {"key": key, "fingerprint": fingerprint,
            "pr_number": pr, "issue_number": issue}


def claim_issue_sync_anchor(repo_key: str, issue_number, agent: str,
                            anchor: dict) -> tuple:
    """原子抢占锚；返回 ``(kind, info)``。

    ``kind`` ∈ ``claimed`` / ``duplicate`` / ``degraded``。``duplicate`` 表示 TTL
    内该 PR 已交棒（或占位仍在 claim 超时内），调用方应返回
    ``issue_sync_already_handed_off`` 而不是重派。台账异常按 ``degraded`` 放行，
    由既有指纹/活跃门禁兜底，不因锚台账故障阻断交办。
    """
    from src.api.a2a_dispatch_idempotency import claim_dispatch_fingerprint

    _anchor = anchor or {}
    kind, info = claim_dispatch_fingerprint(
        repo_key, issue_number, agent, str(_anchor.get("fingerprint") or ""),
        window_seconds=issue_sync_anchor_ttl_seconds(),
        claim_timeout_seconds=_CLAIM_TIMEOUT_SECONDS)
    if kind == "duplicate":
        _info = info if isinstance(info, dict) else {}
        _info = {**_info,
                 "issue_sync_key": _anchor.get("key", ""),
                 "pr_number": _anchor.get("pr_number", ""),
                 "issue_number": _anchor.get("issue_number", "")}
        return "duplicate", _info
    return kind, info


def bind_issue_sync_anchor(repo_key: str, anchor: dict, event_seq: int,
                           status: str = "running") -> bool:
    """把锚绑定到真实派发事件；后续重复交办据此回显原事件。

    用 upsert 而非纯 UPDATE：force 跳过 claim 后首次交办可能没有占位行，纯
    UPDATE 命中 0 行会让锚缺失、下一轮普通对账再次交棒。
    """
    from src.api.a2a_dispatch_idempotency import upsert_dispatch_fingerprint

    _anchor = anchor or {}
    if not event_seq:
        return False
    return upsert_dispatch_fingerprint(
        repo_key, str(_anchor.get("fingerprint") or ""),
        _anchor.get("issue_number", ""), "", int(event_seq),
        status=status, window_seconds=issue_sync_anchor_ttl_seconds())


def release_issue_sync_anchor(repo_key: str, anchor: dict) -> None:
    """事件未落库时释放占位，避免空占位在 claim 超时前挡住本次合法重派。"""
    from src.api.a2a_dispatch_idempotency import release_dispatch_fingerprint

    _anchor = anchor or {}
    release_dispatch_fingerprint(repo_key, str(_anchor.get("fingerprint") or ""))


def record_issue_sync_anchor_skip(repo_key: str, issue_number, agent: str,
                                  anchor: dict, info: dict) -> str:
    """重复锚跳过留痕（``event_skipped``，不写 ``events``）。"""
    from src.domains.runtime.event_store import append_skipped_event

    _anchor = anchor or {}
    _info = info if isinstance(info, dict) else {}
    detail = (f"target={agent} key={_anchor.get('key', '')} "
              f"pr={_anchor.get('pr_number', '')} issue={_anchor.get('issue_number', '')} "
              f"existing_seq={int(_info.get('seq') or 0)} "
              f"status={_info.get('status', '')} dedup_reason=issue_sync_anchor")
    try:
        append_skipped_event(
            repo_key, "a2a_event", ISSUE_SYNC_ANCHOR_DUPLICATE_REASON, detail,
            issue_id=f"#{_normalize_number(issue_number)}" if issue_number else "")
    except Exception as exc:  # noqa: BLE001 - 留痕失败不改变判重结果
        log.warning(f"issue-sync anchor: record skip failed: {exc}")
    return detail
