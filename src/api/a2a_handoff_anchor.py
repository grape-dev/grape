from __future__ import annotations

import hashlib
import os

from src.kernel.config import log

ISSUE_SYNC_ANCHOR_MARKER = "issue-sync"
ISSUE_SYNC_ANCHOR_DUPLICATE_REASON = "issue_sync_already_handed_off"

_DEFAULT_TTL_SECONDS = 30 * 24 * 3600
_MIN_TTL_SECONDS = 60
_MAX_TTL_SECONDS = 90 * 24 * 3600

_CLAIM_TIMEOUT_SECONDS = 300

_MARKER_KEYS = ("handoff_kind",)
_MARKER_VALUES = (ISSUE_SYNC_ANCHOR_MARKER, "issue_sync")


def issue_sync_anchor_ttl_seconds() -> int:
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
    from src.api.a2a_dispatch_idempotency import upsert_dispatch_fingerprint

    _anchor = anchor or {}
    if not event_seq:
        return False
    return upsert_dispatch_fingerprint(
        repo_key, str(_anchor.get("fingerprint") or ""),
        _anchor.get("issue_number", ""), "", int(event_seq),
        status=status, window_seconds=issue_sync_anchor_ttl_seconds())


def release_issue_sync_anchor(repo_key: str, anchor: dict) -> None:
    from src.api.a2a_dispatch_idempotency import release_dispatch_fingerprint

    _anchor = anchor or {}
    release_dispatch_fingerprint(repo_key, str(_anchor.get("fingerprint") or ""))


def record_issue_sync_anchor_skip(repo_key: str, issue_number, agent: str,
                                  anchor: dict, info: dict) -> str:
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
    except Exception as exc:
        log.warning(f"issue-sync anchor: record skip failed: {exc}")
    return detail
