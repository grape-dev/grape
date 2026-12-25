"""Mgmt-side consumption of VCS role webhook events persisted by the runtime inbox."""

from __future__ import annotations

import json
import os

from src.domains.authz.vcs_role_sync_common import _meta_get, _meta_set
from src.kernel.config import log
from src.kernel.webhook_events import is_repo_rename_event, parse_repo_rename_payload

_WEBHOOK_EVENT_TOKENS = ("member", "rename", "renamed")
_CURSOR_AT_KEY = "vcs_role_webhook_cursor_at"
_CURSOR_ID_KEY = "vcs_role_webhook_cursor_id"
# <undecided: pending-values> 单轮消费事件数缺五源来源，登记见 docs/issue-8031/pending-values.md
_WEBHOOK_EVENT_BATCH_DEFAULT = 200


def _webhook_event_batch_size() -> int:
    raw = os.environ.get("GRAPE_AUTHZ_WEBHOOK_BATCH_SIZE", "").strip()
    try:
        value = int(raw) if raw else _WEBHOOK_EVENT_BATCH_DEFAULT
    except ValueError:
        value = _WEBHOOK_EVENT_BATCH_DEFAULT
    return max(1, value)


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


def consume_webhook_events(*, limit: int | None = None) -> dict:
    from src.domains.runtime import public as runtime_public

    batch = int(limit) if limit and int(limit) > 0 else _webhook_event_batch_size()
    after_at = _meta_get(_CURSOR_AT_KEY)
    after_id = _meta_get(_CURSOR_ID_KEY)
    try:
        rows = runtime_public.list_webhook_inbox_events(
            after_created_at=after_at, after_id=after_id,
            tokens=_WEBHOOK_EVENT_TOKENS, limit=batch)
    except Exception as exc:  # noqa: BLE001 - 收件箱读失败不能拖垮对账周期
        log.warning(f"[VCS_ROLE_SYNC] webhook inbox read failed: {exc}")
        return {"processed": 0, "handled": 0, "error": str(exc)[:200]}
    processed = 0
    handled = 0
    last_at = after_at
    last_id = after_id
    for row in rows or []:
        event_at = str(row.get("created_at") or "")
        event_id = str(row.get("id") or "")
        try:
            result = _handle_webhook_event_row(row)
        except Exception as exc:  # noqa: BLE001 - 保留游标等待下一轮重试
            log.warning(f"[VCS_ROLE_SYNC] webhook event failed id={event_id}: {exc}")
            break
        processed += 1
        if result.get("handled"):
            handled += 1
        last_at, last_id = event_at, event_id
    if processed:
        _meta_set(_CURSOR_AT_KEY, last_at)
        _meta_set(_CURSOR_ID_KEY, last_id)
    return {"processed": processed, "handled": handled,
            "cursor": [last_at, last_id]}