"""Mgmt-side consumption of VCS role webhook events persisted by the runtime inbox."""

from __future__ import annotations

import json
import os

from src.domains.authz.vcs_role_sync_common import (
    _meta_delete, _meta_get, _meta_set,
)
from src.kernel.config import log
from src.kernel.webhook_events import (
    is_member_event, is_repo_rename_event, parse_repo_rename_payload,
)

_WEBHOOK_EVENT_TOKENS = ("member", "rename", "renamed")
_CURSOR_AT_KEY = "vcs_role_webhook_cursor_at"
_CURSOR_ID_KEY = "vcs_role_webhook_cursor_id"
_FAIL_KEY_PREFIX = "vcs_role_webhook_fail:"
_DEAD_KEY_PREFIX = "vcs_role_webhook_dead:"
_DEAD_TOTAL_KEY = "vcs_role_webhook_dead_total"
# <undecided: pending-values> 单轮消费事件数缺五源来源，登记见 docs/issue-8031/pending-values.md
_WEBHOOK_EVENT_BATCH_DEFAULT = 200
# <undecided: pending-values> 毒事件重试上限缺五源来源，登记见 docs/issue-8031/pending-values.md
_WEBHOOK_EVENT_MAX_ATTEMPTS_DEFAULT = 3


def _webhook_event_batch_size() -> int:
    raw = os.environ.get("GRAPE_AUTHZ_WEBHOOK_BATCH_SIZE", "").strip()
    try:
        value = int(raw) if raw else _WEBHOOK_EVENT_BATCH_DEFAULT
    except ValueError:
        value = _WEBHOOK_EVENT_BATCH_DEFAULT
    return max(1, value)


def _webhook_event_max_attempts() -> int:
    raw = os.environ.get("GRAPE_AUTHZ_WEBHOOK_EVENT_MAX_ATTEMPTS", "").strip()
    try:
        value = int(raw) if raw else _WEBHOOK_EVENT_MAX_ATTEMPTS_DEFAULT
    except ValueError:
        value = _WEBHOOK_EVENT_MAX_ATTEMPTS_DEFAULT
    return max(1, value)


def _is_authz_webhook_row(row: dict) -> bool:
    raw_payload = row.get("payload")
    if isinstance(raw_payload, dict):
        payload = raw_payload
    elif isinstance(raw_payload, str):
        try:
            payload = json.loads(raw_payload)
        except (TypeError, ValueError):
            payload = {}
    else:
        payload = {}
    event_header = str(row.get("event_header") or "")
    return is_member_event(event_header, payload) or is_repo_rename_event(event_header, payload)


def _handle_webhook_event_row(row: dict) -> dict:
    from src.domains.authz import vcs_role_sync as core

    repo_key = str(row.get("repo_key") or "")
    provider = str(row.get("provider") or "").strip().lower()
    provider = provider or repo_key.split(":", 1)[0]
    event_header = str(row.get("event_header") or "")
    raw_payload = row.get("payload")
    if isinstance(raw_payload, str):
        try:
            payload = json.loads(raw_payload)
        except (TypeError, ValueError):
            payload = {}
    elif isinstance(raw_payload, dict):
        payload = raw_payload
    else:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    if core.parse_member_event(provider, repo_key, event_header, payload) is not None:
        result = core.handle_member_event(provider, repo_key, event_header, payload)
        log.info(f"[VCS_ROLE_SYNC] webhook member event handled repo={repo_key} "
                 f"event={event_header} enqueued={result.get('enqueued')} "
                 f"reason={result.get('reason', '')}")
        return {"handled": True, "kind": "member", **result}
    if not is_repo_rename_event(event_header, payload):
        return {"handled": False}
    info = parse_repo_rename_payload(payload, provider)
    if info.get("status") != "repo_renamed":
        log.info(f"[VCS_ROLE_SYNC] webhook repo rename skipped repo={repo_key}: "
                 f"{info.get('message', '')}")
        return {"handled": False, "kind": "repo-rename",
                "reason": info.get("message", "")}
    old_repo_key = info["old_repo_key"]
    new_repo_key = info["new_repo_key"]
    old_scope = core.repo_scope_for(old_repo_key)
    new_scope = core.repo_scope_for(new_repo_key)
    out: dict = {"handled": True, "kind": "repo-rename"}
    if old_scope and new_scope and old_scope != new_scope:
        out["authz_migrated"] = core.migrate_repo_authz(
            old_repo_key, new_repo_key, old_scope=old_scope, new_scope=new_scope)
    out["enqueued"] = core.enqueue_repo_users(new_repo_key, trigger="org-rename")
    log.info(f"[VCS_ROLE_SYNC] webhook repo rename handled {old_repo_key} -> "
             f"{new_repo_key} enqueued={out.get('enqueued')}")
    return out


def _record_failure(event_id: str, row: dict, exc: Exception) -> int:
    fails = 0
    try:
        fails = int(_meta_get(f"{_FAIL_KEY_PREFIX}{event_id}") or 0)
    except ValueError:
        fails = 0
    fails += 1
    _meta_set(f"{_FAIL_KEY_PREFIX}{event_id}", str(fails))
    return fails


def _dead_letter(event_id: str, row: dict, exc: Exception, fails: int) -> None:
    entry = json.dumps({
        "id": event_id,
        "repo_key": str(row.get("repo_key") or ""),
        "event_header": str(row.get("event_header") or ""),
        "attempts": fails,
        "error": str(exc)[:120],
    }, ensure_ascii=False)
    _meta_set(f"{_DEAD_KEY_PREFIX}{event_id}", entry[:255])
    _meta_delete(f"{_FAIL_KEY_PREFIX}{event_id}")
    try:
        total = int(_meta_get(_DEAD_TOTAL_KEY) or 0) + 1
    except ValueError:
        total = 1
    _meta_set(_DEAD_TOTAL_KEY, str(total))
    log.warning(f"[VCS_ROLE_SYNC] webhook event dead-lettered id={event_id} "
                f"repo={row.get('repo_key', '')} event={row.get('event_header', '')} "
                f"attempts={fails}: {exc}")


def consume_webhook_events(*, limit: int | None = None) -> dict:
    from src.domains.runtime import public as runtime_public

    batch = int(limit) if limit and int(limit) > 0 else _webhook_event_batch_size()
    max_attempts = _webhook_event_max_attempts()
    after_at = _meta_get(_CURSOR_AT_KEY)
    after_id = _meta_get(_CURSOR_ID_KEY)
    try:
        scan = runtime_public.scan_webhook_inbox_events(
            after_created_at=after_at, after_id=after_id,
            tokens=_WEBHOOK_EVENT_TOKENS, limit=batch)
    except Exception as exc:  # noqa: BLE001 - 收件箱读失败不能拖垮对账周期
        log.warning(f"[VCS_ROLE_SYNC] webhook inbox read failed: {exc}")
        return {"processed": 0, "handled": 0, "failed": 0, "dead_lettered": 0,
                "error": str(exc)[:200]}
    rows = scan.get("events") if isinstance(scan, dict) else (scan or [])
    scanned_cursor = scan.get("cursor") if isinstance(scan, dict) else None
    rows = [r for r in (rows or []) if _is_authz_webhook_row(r)]
    processed = 0
    handled = 0
    failed = 0
    dead_lettered = 0
    last_at = after_at
    last_id = after_id
    retry_blocked = False
    for row in rows:
        event_at = str(row.get("created_at") or "")
        event_id = str(row.get("id") or "")
        try:
            result = _handle_webhook_event_row(row)
        except Exception as exc:  # noqa: BLE001
            fails = _record_failure(event_id, row, exc)
            if fails < max_attempts:
                log.warning(f"[VCS_ROLE_SYNC] webhook event failed id={event_id} "
                            f"attempt={fails}/{max_attempts}: {exc}")
                failed += 1
                retry_blocked = True
                break
            _dead_letter(event_id, row, exc, fails)
            dead_lettered += 1
            processed += 1
            last_at, last_id = event_at, event_id
            continue
        _meta_delete(f"{_FAIL_KEY_PREFIX}{event_id}")
        processed += 1
        if result.get("handled"):
            handled += 1
        last_at, last_id = event_at, event_id
    if not retry_blocked and scanned_cursor:
        last_at = str(scanned_cursor[0] or last_at)
        last_id = str(scanned_cursor[1] or last_id)
    if (last_at, last_id) != (after_at, after_id):
        _meta_set(_CURSOR_AT_KEY, last_at)
        _meta_set(_CURSOR_ID_KEY, last_id)
    return {"processed": processed, "handled": handled, "failed": failed,
            "dead_lettered": dead_lettered, "cursor": [last_at, last_id]}