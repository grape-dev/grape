
from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta, timezone

from src.kernel.config import log

from src.domains.mgmt.user.hosting_alignment import (
    ALIGN_COOLDOWN_TTL_SECONDS,
    ALIGN_LEASE_TTL_SECONDS,
    _acquire_align_lease,
    _align_cooldown_ttl,
    _align_lease_ttl,
    _cooldown_active,
    _org_member_ok,
    _org_membership_lookup_failed,
    _owner_facts_from_maps,
    _owner_mode_rows,
    _paged_scan,
    _release_align_lease,
    _renew_align_lease,
    _row_owner_facts,
    _set_align_cooldown,
    _structured_upstream_status,
    webhook_align_cooldown_key,
    webhook_align_lease_key,
)

COOLDOWN_SEC = 3600

PENDING_STATUS = "webhook_pending"
PENDING_STEP = "webhook_alignment"

ADMIN_REQUIRED_STATUS = "admin_required"
ADMIN_REQUIRED_STEP = "webhook_admin_required"

WEBHOOK_ADMIN_REQUIRED = "REPO_ADMIN_REQUIRED"
WEBHOOK_SECRET_NOT_APPLICABLE = "WEBHOOK_SECRET_NOT_APPLICABLE"
WEBHOOK_URL_NOT_CONFIGURED = "WEBHOOK_URL_NOT_CONFIGURED"
WEBHOOK_NO_CREDENTIAL = "WEBHOOK_NO_CREDENTIAL"


class WebhookAlignError(RuntimeError):

    def __init__(self, error_code: str, message: str):
        super().__init__(message)
        self.error_code = error_code


from src.domains.mgmt.user.host_status import TERMINAL

_TERMINAL_ALIGN_ACTIONS = frozenset(TERMINAL)

_ADMIN_CAPABLE_SOURCES = frozenset(
    {"host_user", "platform_column", "repo_credential", "resolver"})


def _admin_token_available(candidates) -> bool:
    return any(str(src or "") in _ADMIN_CAPABLE_SOURCES
               for src, _tok in (candidates or []))


def _github_without_admin(repo_key: str, cfg: dict, candidates) -> bool:
    if str((cfg or {}).get("webhook_dialect") or "") != "github_web":
        return False
    try:
        from src.domains.mgmt.user.db import get_host_user_id

        uid = str(get_host_user_id(repo_key) or "")
    except Exception as e:
        log.warning(f"webhook alignment: read host user failed ({repo_key}): {e}")
        uid = ""
    if uid and uid not in ("0", "None"):
        return False
    return not _admin_token_available(candidates)


def terminal_align_status(repo_key: str) -> str | None:
    try:
        from src.domains.mgmt.user.db import get_host_status

        status = str(get_host_status(repo_key) or "")
        return status if status in _TERMINAL_ALIGN_ACTIONS else None
    except Exception as e:
        log.warning(f"webhook alignment: read host status failed ({repo_key}): {e}")
        return None

SIGNATURE_REASONS = ("mismatch", "signature_mismatch", "token_mismatch")


_PING_ATTEMPTS = 3
_DELIVERY_PAGE_SIZE = 5
_PING_POLL_INTERVAL_SEC = 1.0
from src.domains.mgmt.user.repo_manager import ERR_TEXT_MAX as _ERR_TEXT_MAX

RECONCILE_WINDOW_SEC = 900


def _audit_webhook_event(event_type: str, detail: dict) -> None:
    try:
        from src.domains.insight import public as _insight_public

        _insight_public.audit_track_event(event_type, detail)
    except Exception as e:
        log.warning(f"webhook audit failed ({event_type}): {e}")


def _record_outcome(provider: str, outcome: str) -> None:
    try:
        from src.kernel import webhook_metrics as _metrics

        _metrics.record_alignment(provider, outcome)
    except Exception as e:
        log.debug(f"webhook alignment metric skipped (provider={provider}, "
                  f"outcome={outcome}): {e}")



FAILURE_RECONCILE_COOLDOWN_SEC = 60

_FAILURE_RECONCILE_MAX = 4096

_FAILURE_RECONCILE_TTL_SEC = 600

_FAILURE_RECONCILE_AT: dict[str, float] = {}

_FAILURE_RECONCILE_LOCK = threading.Lock()


def _prune_failure_reconcile_locked(now: float) -> None:
    if not _FAILURE_RECONCILE_AT:
        return
    stale = [k for k, t in _FAILURE_RECONCILE_AT.items()
             if not t or (now - float(t)) > _FAILURE_RECONCILE_TTL_SEC]
    for k in stale:
        _FAILURE_RECONCILE_AT.pop(k, None)
    if len(_FAILURE_RECONCILE_AT) > _FAILURE_RECONCILE_MAX:
        keep = dict(sorted(list(_FAILURE_RECONCILE_AT.items()),
                           key=lambda kv: kv[1])[-_FAILURE_RECONCILE_MAX:])
        _FAILURE_RECONCILE_AT.clear()
        _FAILURE_RECONCILE_AT.update(keep)


def _failure_reconcile_last(rk: str) -> float:
    with _FAILURE_RECONCILE_LOCK:
        return float(_FAILURE_RECONCILE_AT.get(rk, 0.0) or 0.0)


def _acquire_reconcile_slot(rk: str, now: float) -> bool:
    if not rk:
        return False
    with _FAILURE_RECONCILE_LOCK:
        _prune_failure_reconcile_locked(now)
        last = float(_FAILURE_RECONCILE_AT.get(rk, 0.0) or 0.0)
        if last and (now - last) < FAILURE_RECONCILE_COOLDOWN_SEC:
            return False
        _FAILURE_RECONCILE_AT[rk] = now
        return True


def _release_reconcile_slot(rk: str, stamp: float) -> None:
    with _FAILURE_RECONCILE_LOCK:
        if float(_FAILURE_RECONCILE_AT.get(rk, 0.0) or 0.0) == float(stamp):
            _FAILURE_RECONCILE_AT.pop(rk, None)


def _mark_failure_reconcile(rk: str, now: float | None = None) -> None:
    if not rk:
        return
    with _FAILURE_RECONCILE_LOCK:
        _FAILURE_RECONCILE_AT[rk] = time.time() if now is None else now


def _prune_failure_reconcile(now: float) -> None:
    with _FAILURE_RECONCILE_LOCK:
        _prune_failure_reconcile_locked(now)


def _reconcile_target(provider: str, owner: str, repo: str, webhook_url: str):
    from src.domains.mgmt.user.repo_manager import get_hosting_provider_config

    cfg = get_hosting_provider_config(provider) or {}
    find_fn = cfg.get("find_webhook")
    if not callable(find_fn):
        return None
    if not webhook_url:
        from src.domains.mgmt.user.db import (
            _rebuild_webhook_url_for_provider, get_webhook_url,
        )

        _authority = get_webhook_url()
        if not _authority:
            return None
        webhook_url = _rebuild_webhook_url_for_provider(_authority, provider)
    return cfg, find_fn, webhook_url


def _reconcile_reason(reason: str) -> str:
    _reason = str(reason or "")[:_ERR_TEXT_MAX]
    return f"；失败原因: {_reason}" if _reason else ""


def _audit_reconcile_outcome(action: str, rk: str, provider: str = "",
                             hook_id: int = 0, reason: str = "") -> None:
    try:
        _audit_webhook_event("webhook.failure_reconcile", {
            "repo_key": rk, "provider": provider, "action": action,
            "webhook_id": int(hook_id or 0),
            "reason": str(reason or "")[:_ERR_TEXT_MAX],
        })
    except Exception as _e:
        log.warning(f"webhook reconcile audit failed ({rk}/{action}): {_e}")


def _apply_reconcile_missing(rk: str, owner: str, repo: str, provider: str,
                             reason: str) -> None:
    from src.domains.mgmt.user.db import (
        add_managed_repo, managed_repo_exists, upsert_host_status,
    )

    if managed_repo_exists(rk):
        add_managed_repo(rk, owner, repo, webhook_id=0,
                         dev_scene=None, bot_username=None)
    upsert_host_status(
        rk, "webhook_missing", "webhook_reconcile_missing",
        "上游确认无匹配 webhook，已清除本地 hook id（webhook_secret 保留为可恢复副本）"
        f"{_reconcile_reason(reason)}", touch=False)
    _audit_webhook_event("webhook.failure_reconcile", {
        "repo_key": rk, "provider": provider, "action": "missing",
    })


def _restore_reconcile_secret(cfg: dict, rk: str, token: str, owner: str, repo: str,
                              hook_id: int) -> str:
    try:
        from src.domains.mgmt.user.db import get_webhook_secret

        _reader = cfg.get("read_webhook_password")
        if callable(_reader) and not (get_webhook_secret(rk) or ""):
            _up = _reader(token, owner, repo, hook_id)
            if isinstance(_up, str) and _up:
                return _up
    except Exception as _re:
        log.warning(f"webhook failure reconcile: read upstream secret failed ({rk}): {_re}")
    return ""


def _apply_reconcile_hit(rk: str, owner: str, repo: str, provider: str, hook_id: int,
                         reason: str, secret_restored: str) -> None:
    from src.domains.mgmt.user.db import (
        add_managed_repo, managed_repo_exists, upsert_host_status,
    )

    from src.domains.mgmt.user.db import update_host_diagnostics
    _registered = managed_repo_exists(rk)
    if _registered:
        add_managed_repo(rk, owner, repo, webhook_id=hook_id,
                         webhook_secret=secret_restored,
                         dev_scene=None, bot_username=None)
    if _registered:
        update_host_diagnostics(
            rk, "webhook_reconcile",
            f"上游 webhook 仍存在（id={hook_id}），已复用本地记录"
            f"{'，已从上游回读验签密钥' if secret_restored else ''}"
            f"{_reconcile_reason(reason)}")
    _audit_webhook_event("webhook.failure_reconcile", {
        "repo_key": rk, "provider": provider, "action": "reused",
        "webhook_id": hook_id, "secret_restored": bool(secret_restored),
        "registered": _registered,
    })


def reconcile_after_host_failure(repo_key: str, *, token: str = "", owner: str = "",
                                 repo: str = "", webhook_url: str = "",
                                 reason: str = "", cool_unknown: bool = False) -> dict:
    from src.kernel.repo_key import parse_repo_key, to_repo_key

    rk = to_repo_key(repo_key) or str(repo_key or "")
    _skip = {"repo_key": rk, "action": "skipped_no_token", "webhook_id": 0}
    if not rk or not token:
        _audit_reconcile_outcome("skipped_no_token", rk, reason="no_token_or_repo_key")
        return _skip
    _prov, _rk_owner, _rk_repo = parse_repo_key(rk)
    owner = owner or _rk_owner
    repo = repo or _rk_repo
    now = time.time()
    if not _acquire_reconcile_slot(rk, now):
        return {"repo_key": rk, "action": "cooled", "webhook_id": 0}
    try:
        _target = _reconcile_target(_prov, owner, repo, webhook_url)
    except Exception as e:
        log.warning(f"webhook failure reconcile: resolve target failed ({rk}): {e}")
        _target = None
    if not _target:
        _release_reconcile_slot(rk, now)
        _audit_reconcile_outcome("skipped_no_token", rk, _prov,
                                 reason="reconcile_target_unresolved")
        return _skip
    _cfg, _find_fn, _url = _target
    try:
        _found = _find_fn(token, owner, repo, _url)
    except Exception as e:
        log.warning(f"webhook failure reconcile: query failed ({rk}): {e}")
        _record_outcome(_prov, "reconcile_unknown")
        _audit_reconcile_outcome("unknown", rk, _prov, reason=str(e))
        if cool_unknown:
            _mark_failure_reconcile(rk, now)
        else:
            _release_reconcile_slot(rk, now)
        return {"repo_key": rk, "action": "unknown", "webhook_id": 0}
    try:
        if _found is None:
            _apply_reconcile_missing(rk, owner, repo, _prov, reason)
            _record_outcome(_prov, "reconcile_missing")
            _mark_failure_reconcile(rk, now)
            return {"repo_key": rk, "action": "missing", "webhook_id": 0}
        _hook_id = int(_found)
        if _hook_id <= 0:
            raise ValueError(f"find_webhook returned non-positive id: {_found!r}")
        _secret_restored = _restore_reconcile_secret(_cfg, rk, token, owner, repo, _hook_id)
        _apply_reconcile_hit(rk, owner, repo, _prov, _hook_id, reason, _secret_restored)
        _record_outcome(_prov, "reconcile_reused")
        _mark_failure_reconcile(rk, now)
        return {"repo_key": rk, "action": "reused", "webhook_id": _hook_id}
    except Exception as e:
        log.warning(f"webhook failure reconcile: apply failed ({rk}): {e}")
        _audit_reconcile_outcome("unknown", rk, _prov, reason=f"apply_failed: {e}")
        _release_reconcile_slot(rk, now)
        return {"repo_key": rk, "action": "unknown", "webhook_id": 0}


def _reconcile_after_failed_build(repo_key: str, candidates, webhook_url: str,
                                  err) -> str:
    tokens: list[str] = []
    if isinstance(candidates, str):
        tokens = [candidates.strip()] if candidates.strip() else []
    else:
        for _item in candidates or []:
            if isinstance(_item, str) and _item.strip():
                tokens.append(_item.strip())
            elif isinstance(_item, (tuple, list)) and len(_item) == 2 and _item[1]:
                tokens.append(str(_item[1]).strip())
    if not tokens:
        return "skipped_no_token"
    _last = "skipped_no_token"
    for _tok in tokens:
        if not _tok:
            continue
        out = reconcile_after_host_failure(
            repo_key, token=_tok,
            webhook_url=webhook_url or "", reason=str(err)[:_ERR_TEXT_MAX])
        _action = str(out.get("action") or "")
        _last = _action or _last
        if _action in ("reused", "missing"):
            return _action
        if _action == "cooled":
            return _action
    if _last == "unknown":
        _mark_failure_reconcile(repo_key)
    return _last



def _delivery_ok(delivery: dict) -> bool:
    if not isinstance(delivery, dict):
        return False
    code = delivery.get("status_code")
    if isinstance(code, int):
        return 200 <= code < 300
    status = str(delivery.get("status", "") or "").upper()
    return status in ("OK", "200", "201", "202", "204")


def _delivery_time(delivery: dict) -> "datetime | None":
    raw = str((delivery or {}).get("delivered_at") or "")
    if not raw:
        return None
    try:
        _dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return _dt if _dt.tzinfo is not None else _dt.replace(tzinfo=timezone.utc)


_BEFORE_PROBE = datetime.min.replace(tzinfo=timezone.utc)


PING_OK, PING_MISMATCH, PING_UNAVAILABLE = "ok", "mismatch", "unavailable"


def probe_github_webhook_ping(api_token: str, owner: str, repo: str, hook_id: int,
                              api_base: str = "", *, attempts: int = _PING_ATTEMPTS,
                              sleep=None) -> str:
    if not hook_id or not api_token:
        return PING_UNAVAILABLE
    _sleep = sleep or time.sleep
    import urllib.parse as _up

    from src.domains.mgmt.user.repo_manager import _GITHUB_API_BASE, _github_req

    hook_url = (f"{api_base or _GITHUB_API_BASE}/repos/{owner}/"
                f"{_up.quote(repo, safe='')}/hooks/{int(hook_id)}")
    log.info(f"webhook ping probe: POST {owner}/{repo}#{hook_id}/pings")
    _probe_started = datetime.now(timezone.utc)
    try:
        _github_req("POST", f"{hook_url}/pings", api_token)
    except Exception as e:
        log.warning(f"webhook ping probe failed {owner}/{repo}#{hook_id}: {e}")
        return PING_UNAVAILABLE
    _saw_ping = False
    for _attempt in range(max(1, int(attempts))):
        try:
            deliveries = _github_req(
                "GET", f"{hook_url}/deliveries?per_page={_DELIVERY_PAGE_SIZE}", api_token)
        except Exception as e:
            log.warning(f"webhook ping probe: read deliveries failed {owner}/{repo}#{hook_id}: {e}")
            deliveries = []
        if isinstance(deliveries, list):
            _pings = [d for d in deliveries
                      if isinstance(d, dict) and str(d.get("event") or "").lower() == "ping"]
            log.info(f"webhook ping probe: GET deliveries {owner}/{repo}#{hook_id} "
                     f"attempt={_attempt + 1}/{attempts} deliveries={len(deliveries)} "
                     f"ping_events={len(_pings)} statuses="
                     f"{[d.get('status_code') for d in _pings[:3] if isinstance(d, dict)]}")
            if _pings:
                _saw_ping = True
                _fresh = [d for d in _pings
                          if (_delivery_time(d) or _BEFORE_PROBE) >= _probe_started]
                _fresh.sort(key=lambda d: _delivery_time(d), reverse=True)
                log.info(f"webhook ping probe: fresh ping deliveries={len(_fresh)} "
                         f"{owner}/{repo}#{hook_id}")
                if _fresh:
                    if _delivery_ok(_fresh[0]):
                        return PING_OK
                    log.warning(
                        f"webhook ping probe: latest ping delivery non-2xx "
                        f"status_code={_fresh[0].get('status_code')} {owner}/{repo}#{hook_id}")
                    return PING_MISMATCH
        if _attempt + 1 < max(1, int(attempts)):
            _sleep(_PING_POLL_INTERVAL_SEC)
    if _saw_ping:
        log.warning(f"webhook ping probe: only stale ping deliveries after {attempts} "
                    f"attempt(s), cannot attribute {owner}/{repo}#{hook_id}")
        return PING_UNAVAILABLE
    log.warning(f"webhook ping probe: no ping delivery yet, cannot judge "
                f"{owner}/{repo}#{hook_id}")
    return PING_UNAVAILABLE



def _iso_before(seconds: float = 0, days: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds, days=days)).isoformat()


def _default_token_candidates(repo_key: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []

    def _add(source: str, tok) -> None:
        tok = str(tok or "")
        if tok and all(tok != t for _, t in out):
            out.append((source, tok))

    try:
        from src.domains.mgmt.user.db import get_host_user_id

        uid = str(get_host_user_id(repo_key) or "")
        if uid and uid not in ("0", "None"):
            from src.domains.mgmt.public import get_grape_account_by_id
            from src.api.deps import get_user_token_for_repo

            acc = get_grape_account_by_id(uid)
            if acc:
                _add("host_user", get_user_token_for_repo(
                    repo_key, str(acc.get("username") or ""), user_id=uid))
    except Exception as e:
        log.warning(f"webhook alignment: host user token lookup failed ({repo_key}): {e}")
    try:
        from src.domains.mgmt.user.db import get_platform_webhook_token

        _add("platform_column", get_platform_webhook_token(repo_key))
    except Exception as e:
        log.warning(f"webhook alignment: platform column lookup failed ({repo_key}): {e}")
    try:
        from src.domains.insight import public as _insight_public
        from src.domains.mgmt.user.db import _decrypt_repo_secret

        _rc_val = _insight_public.repo_credential_value(repo_key, "webhook") or ""
        if _rc_val:
            try:
                _rc_val = _decrypt_repo_secret(_rc_val)
            except Exception as e:
                log.warning(f"webhook alignment: rc secret unusable (decrypt failed) "
                            f"({repo_key}): {type(e).__name__}")
                _rc_val = ""
        _add("repo_credential", _rc_val)
    except Exception as e:
        log.warning(f"webhook alignment: rc webhook lookup failed ({repo_key}): {e}")
    try:
        from src.domains.mgmt.user.db import get_repo_bot_token_no_global

        _add("repo_bot", get_repo_bot_token_no_global(repo_key))
    except Exception as e:
        log.warning(f"webhook alignment: repo bot token lookup failed ({repo_key}): {e}")
    try:
        from src.domains.mgmt.user.repo_manager import get_hosting_provider_config
        from src.kernel.repo_key import parse_repo_key

        provider, _, _ = parse_repo_key(repo_key)
        _add("global_bot",
             (get_hosting_provider_config(provider) or {}).get("bot_token"))
    except Exception as e:
        log.warning(f"webhook alignment: global bot token lookup failed ({repo_key}): {e}")
    return out


def candidates_with_caller_token(repo_key: str, token: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    _tok = str(token or "")
    if _tok:
        out.append(("resolver", _tok))
    for source, cand in _default_token_candidates(repo_key):
        if _tok and cand == _tok:
            continue
        out.append((str(source), str(cand)))
    return out


def clear_path_a_stale_secrets(*, providers: set[str] | None = None, apply: bool = True,
                               rows_provider=None, legacy_clear: bool = False) -> dict:
    if not legacy_clear:
        return {"total": 0, "cleared": 0, "skipped": 0, "items": [],
                "disabled": True, "reason": "legacy_clear_disabled"}
    from src.domains.mgmt.user.db import clear_managed_repo_webhook_secret
    from src.domains.mgmt.user.repo_manager import (
        get_hosting_provider_config,
        owner_webhook_mode,
        resolve_use_path_b,
    )
    from src.domains.mgmt.vcs.factory import webhook_secret_migration_protected
    from src.kernel.repo_key import parse_repo_key

    if rows_provider is not None:
        rows = rows_provider()
    else:
        rows = [{"repo_key": r[0]} for r in _paged_scan(
            "SELECT repo_key FROM managed_repos WHERE COALESCE(webhook_secret, '') <> ''")]
    summary = {"total": len(rows), "cleared": 0, "skipped": 0, "items": []}
    for row in rows:
        repo_key = str(row.get("repo_key") or "")
        if not repo_key:
            summary["skipped"] += 1
            continue
        try:
            provider, _, _ = parse_repo_key(repo_key)
            if providers and provider not in providers:
                summary["skipped"] += 1
                continue
            cfg = get_hosting_provider_config(provider)
            if webhook_secret_migration_protected(provider) or owner_webhook_mode(
                    cfg, resolve_use_path_b(cfg, cfg.get("bot_token") or "")):
                summary["skipped"] += 1
                continue
        except Exception as e:
            summary["skipped"] += 1
            log.warning(f"webhook stale-secret: mode resolve failed ({repo_key}): {e}")
            continue
        if not apply:
            summary["items"].append({"repo_key": repo_key, "action": "pending-clear"})
            continue
        if clear_managed_repo_webhook_secret(repo_key):
            summary["cleared"] += 1
            summary["items"].append({"repo_key": repo_key, "action": "cleared"})
            _record_outcome(provider, "cleared")
            _audit_webhook_event("webhook.stale_clear", {
                "repo_key": repo_key, "provider": provider, "action": "cleared",
            })
            log.info(f"webhook stale-secret: cleared path-A webhook_secret for {repo_key}")
        else:
            summary["skipped"] += 1
            summary["items"].append({"repo_key": repo_key, "action": "clear-failed"})
    return summary


def _candidate_tokens(resolver, repo_key: str) -> list[tuple[str, str]]:
    try:
        val = resolver(repo_key)
    except Exception as e:
        log.warning(f"webhook alignment: token resolver failed ({repo_key}): {e}")
        return []
    if isinstance(val, str):
        return [("resolver", val)] if val else []
    out: list[tuple[str, str]] = []
    for item in (val or []):
        if isinstance(item, str) and item:
            out.append(("resolver", item))
        elif isinstance(item, (tuple, list)) and len(item) == 2 and item[1]:
            out.append((str(item[0]), str(item[1])))
    return out


def _align_one(row: dict, authority: str, resolver) -> dict:
    from src.domains.mgmt.user.db import (
        _rebuild_webhook_url_for_provider,
        add_managed_repo,
        clear_managed_repo_webhook_token,
        set_host_status,
    )
    from src.domains.mgmt.user.repo_manager import (
        build_repo_webhook_with_candidates,
    )

    repo_key = row["repo_key"]
    _hook_id = 0
    _owner = str(row.get("owner") or "")
    _repo = str(row.get("repo") or "")
    _url = ""
    _candidates: list = []
    try:
        cfg = row["cfg"]
        _owner = row["owner"]
        _repo = row["repo"]
        _hook_id = int(row.get("hook_id") or 0)
        _url = _rebuild_webhook_url_for_provider(authority, row["provider"])
        _candidates = _candidate_tokens(resolver, repo_key)
        if _github_without_admin(repo_key, cfg, _candidates):
            set_host_status(repo_key, ADMIN_REQUIRED_STATUS, ADMIN_REQUIRED_STEP,
                            "repository admin authorization required", touch=False)
            log.info(f"webhook alignment: {repo_key} admin authorization required")
            return {"repo_key": repo_key, "action": ADMIN_REQUIRED_STATUS,
                    "provider": row["provider"], "old_hook_id": _hook_id}
        if not _candidates:
            raise WebhookAlignError(WEBHOOK_NO_CREDENTIAL,
                                    "no credential available (owner admin required)")
        from src.kernel.otel import feature_span as _fs
        with _fs("webhook.alignment.repo",
                 {"repo_key": repo_key, "provider": row["provider"],
                  "hook_id": _hook_id, "action": "align"}):
            _built = build_repo_webhook_with_candidates(
                cfg, repo_key, _owner, _repo, _url, _hook_id, _candidates)
        new_id, secret = _built["hook_id"], _built["secret"]
        _src_used = _built["token_source"]
        log.info(f"webhook alignment: {repo_key} built with token source={_src_used}")
        add_managed_repo(repo_key, _owner, _repo, webhook_id=new_id,
                         webhook_secret=secret, webhook_url=_url,
                         dev_scene=None, bot_username=None)
        clear_managed_repo_webhook_token(repo_key, row["provider"])
        from src.domains.mgmt.user.db import clear_host_status_no_touch
        clear_host_status_no_touch(repo_key)
        log.info(f"webhook alignment: aligned {repo_key} hook={new_id}")
        return {"repo_key": repo_key, "action": "aligned", "provider": row["provider"],
                "hook_id": new_id, "old_hook_id": _hook_id, "token_source": _src_used}
    except Exception as e:
        _terminal = {}
        try:
            from src.domains.mgmt.user.upstream_error import (
                classify_repo_failure, RESULT_HOST_STATUS,
            )
            _code = _structured_upstream_status(e)
            if _code in (401, 403, 404):
                _terminal = classify_repo_failure(_code, str(e))
                if not _terminal:
                    _res = {401: "credential_rejected", 403: "no_admin",
                            404: "repo_deleted"}[_code]
                    _terminal = {"result": _res, "message": str(e)[:_ERR_TEXT_MAX],
                                 "host_status": RESULT_HOST_STATUS[_res],
                                 "upstream_status": _code}
        except Exception:
            _terminal = {}
        if _terminal:
            log.warning(f"webhook alignment: {repo_key} terminal "
                        f"result={_terminal['result']} ({_terminal['message']})")
        else:
            log.warning(f"webhook alignment: {repo_key} transient failure ({e})")
        try:
            if _terminal:
                set_host_status(repo_key, _terminal["host_status"],
                                "webhook_" + _terminal["result"],
                                _terminal["message"], touch=False)
            else:
                from src.domains.mgmt.user.db import update_host_diagnostics
                update_host_diagnostics(repo_key, PENDING_STEP,
                                        str(e)[:_ERR_TEXT_MAX])
        except Exception as _se:
            log.warning(f"webhook alignment: mark failure failed ({repo_key}): {_se}")
        if not _terminal:
            _set_align_cooldown(repo_key)
        if not _terminal:
            _reconcile_action = _reconcile_after_failed_build(
                repo_key, _candidates, _url, e)
            if _reconcile_action:
                log.info(f"webhook alignment: {repo_key} failure reconcile={_reconcile_action}")
        return {"repo_key": repo_key,
                "action": (_terminal["host_status"] if _terminal else PENDING_STATUS),
                "provider": row["provider"], "old_hook_id": _hook_id,
                **({"result": _terminal["result"]} if _terminal else {}),
                "error": str(e)[:_ERR_TEXT_MAX]}


def align_webhook_secrets(*, providers: set[str] | None = None, apply: bool = True,
                          limit: int | None = None,
                          token_resolver=None, webhook_url: str = "",
                          rows_provider=None) -> dict:
    from src.domains.mgmt.user.db import get_webhook_url

    rows = rows_provider() if rows_provider else _owner_mode_rows(providers)
    _cooldown_cache: dict[str, bool] = {}
    if limit is not None and limit > 0:
        _eligible = []
        for _row in rows:
            _rk0 = str((_row or {}).get("repo_key") or "")
            if _row.get("skipped_reason") == "cross_org":
                _eligible.append(_row)
                continue
            if _rk0:
                _cooled = _cooldown_active(_rk0)
                _cooldown_cache[_rk0] = _cooled
                if _cooled:
                    continue
            _eligible.append(_row)
            if len(_eligible) >= limit:
                break
        rows = _eligible[:limit]
    summary = {"total": len(rows), "aligned": 0, "pending": 0, "skipped": 0,
               "admin_required": 0, "terminal": 0, "cooldown": 0,
               "lease_busy": 0, "items": []}
    if not rows:
        return summary

    _authority = webhook_url or get_webhook_url()
    if not _authority:
        log.warning("webhook alignment: webhook_url not configured, skip entire batch")
        summary["skipped"] = len(rows)
        return summary

    resolver = token_resolver or _default_token_candidates
    seen: set[str] = set()
    for row in rows:
        repo_key = row["repo_key"]
        if repo_key in seen:
            summary["skipped"] += 1
            continue
        seen.add(repo_key)
        _has_owner_fields = ("host_user_id" in row or "org_id" in row
                             or "effective_host_user_id" in row)
        _pre_facts = row.get("_owner_facts")
        _row_facts = (dict(_pre_facts) if isinstance(_pre_facts, dict)
                      else (_row_owner_facts(row) if _has_owner_fields else {
                          "owner_known": True, "cross_org": False,
                          "lookup_failed": False}))
        _prov_row = str(row.get("provider") or "")
        if not _prov_row and ":" in str(repo_key):
            _prov_row = str(repo_key).split(":", 1)[0]
        if _row_facts.get("lookup_failed"):
            summary["skipped"] += 1
            summary["items"].append({"repo_key": repo_key, "action": "skipped",
                                     "skipped_reason": "ownership_unknown"})
            _record_outcome(_prov_row, "skipped_ownership_unknown")
            continue
        if row.get("skipped_reason") == "cross_org" or _row_facts["cross_org"]:
            summary["skipped"] += 1
            summary["items"].append({"repo_key": repo_key, "action": "skipped",
                                     "skipped_reason": "cross_org"})
            _record_outcome(_prov_row, "skipped_cross_org")
            continue
        if not _row_facts["owner_known"] and not row.get("allow_unowned"):
            summary["skipped"] += 1
            summary["items"].append({"repo_key": repo_key, "action": "skipped",
                                     "skipped_reason": "unowned"})
            _record_outcome(_prov_row, "skipped_unowned")
            continue
        if not apply:
            summary["items"].append({"repo_key": repo_key, "action": "pending-align"})
            continue
        if _has_owner_fields and (_cooldown_cache[repo_key]
                                  if repo_key in _cooldown_cache
                                  else _cooldown_active(repo_key)):
            summary["cooldown"] += 1
            summary["skipped"] += 1
            summary["items"].append({"repo_key": repo_key, "action": "skipped",
                                     "skipped_reason": "cooldown"})
            _record_outcome(_prov_row, "skipped_cooldown")
            continue
        if not _acquire_align_lease(repo_key):
            summary["lease_busy"] += 1
            summary["skipped"] += 1
            summary["items"].append({"repo_key": repo_key, "action": "skipped",
                                     "skipped_reason": "lease_busy"})
            _record_outcome(_prov_row, "skipped_lease_busy")
            continue
        try:
            outcome = _align_one(row, _authority, resolver)
            _renew_align_lease(repo_key)
        finally:
            _release_align_lease(repo_key)
        if outcome["action"] in _TERMINAL_ALIGN_ACTIONS:
            if outcome["action"] == ADMIN_REQUIRED_STATUS:
                summary["admin_required"] += 1
            else:
                summary["terminal"] += 1
            summary["items"].append({"repo_key": repo_key,
                                     "action": outcome["action"],
                                     **({"result": outcome["result"]}
                                        if outcome.get("result") else {})})
            _record_outcome(outcome["provider"], outcome["action"])
            _audit_webhook_event("webhook.align", {
                "repo_key": repo_key, "provider": outcome["provider"],
                "action": outcome["action"], "old_hook_id": outcome["old_hook_id"]})
        elif outcome["action"] == "aligned":
            summary["aligned"] += 1
            summary["items"].append({"repo_key": repo_key, "action": "aligned",
                                     "webhook_id": outcome["hook_id"]})
            _record_outcome(outcome["provider"], "aligned")
            _audit_webhook_event("webhook.align", {
                "repo_key": repo_key, "provider": outcome["provider"],
                "action": "aligned", "old_hook_id": outcome["old_hook_id"],
                "new_hook_id": outcome["hook_id"],
                "token_source": outcome["token_source"],
            })
        else:
            summary["pending"] += 1
            summary["items"].append({"repo_key": repo_key, "action": PENDING_STATUS,
                                     "error": outcome.get("error", "")})
            _record_outcome(outcome["provider"], "pending")
            _audit_webhook_event("webhook.align", {
                "repo_key": repo_key, "provider": outcome["provider"],
                "action": "pending", "old_hook_id": outcome["old_hook_id"],
                "error": outcome.get("error", ""),
            })
    return summary



def recent_signature_rejects(window_sec: float = RECONCILE_WINDOW_SEC) -> list[dict]:
    from src.domains.insight import public as _insight_public

    return list(_insight_public.webhook_reject_aggregates(
        _iso_before(seconds=window_sec), SIGNATURE_REASONS) or [])

def reconcile_signature_rejects(*, window_sec: float = RECONCILE_WINDOW_SEC,
                                cooldown_sec: float = COOLDOWN_SEC,
                                now: float | None = None, rejects_provider=None,
                                rebuild=None, managed_only: bool = True) -> dict:
    rows = rejects_provider() if rejects_provider else recent_signature_rejects(window_sec)
    now_ts = time.time() if now is None else float(now)
    _now_ts = now_ts
    _cooldowns = _load_cooldowns()
    rebuild_fn = rebuild or rebuild_managed_webhook
    summary = {"scanned": len(rows), "rebuilt": 0, "cooled": 0,
               "skipped": 0, "failed": 0, "items": []}
    for row in rows:
        repo_key = str(row.get("repo_key") or "")
        if not repo_key:
            summary["skipped"] += 1
            continue
        if managed_only and not _is_managed(repo_key):
            summary["skipped"] += 1
            continue
        terminal = terminal_align_status(repo_key)
        if terminal:
            summary["skipped"] += 1
            summary["items"].append({"repo_key": repo_key, "action": terminal})
            continue
        last = _cooldowns.get(repo_key, 0.0)
        if last and (_now_ts - last) < float(cooldown_sec):
            summary["cooled"] += 1
            summary["items"].append({"repo_key": repo_key, "action": "cooled"})
            _record_outcome(str(row.get("provider") or ""), "cooled")
            continue
        try:
            from src.kernel.otel import feature_span as _fs
            with _fs("webhook.reconcile.repo",
                     {"repo_key": repo_key,
                      "reason": str(row.get("reason") or ""), "action": "rebuild"}):
                result = rebuild_fn(repo_key)
            _cooldowns[repo_key] = _now_ts
            _save_cooldowns(_cooldowns)
            summary["rebuilt"] += 1
            summary["items"].append({"repo_key": repo_key, "action": "rebuilt",
                                     "result": result})
            log.info(f"webhook reconcile: rebuilt {repo_key} reason={row.get('reason')}")
        except Exception as e:
            summary["failed"] += 1
            summary["items"].append({"repo_key": repo_key, "action": "failed",
                                     "error": str(e)[:_ERR_TEXT_MAX]})
            log.warning(f"webhook reconcile: rebuild failed {repo_key}: {e}")
            _cooldowns[repo_key] = _now_ts
            _save_cooldowns(_cooldowns)
    return summary


_COOLDOWNS: dict[str, float] = {}


def _load_cooldowns() -> dict[str, float]:
    return _COOLDOWNS


_COOLDOWN_MAX = 4096
_COOLDOWN_TTL_SEC = 24 * 3600


def _save_cooldowns(state: dict[str, float]) -> None:
    _state = dict(state)
    _ref = max([float(v or 0) for v in _state.values()]) if _state else time.time()
    snapshot = {k: v for k, v in _state.items()
                if _ref - float(v or 0) < _COOLDOWN_TTL_SEC}
    if len(snapshot) > _COOLDOWN_MAX:
        snapshot = dict(sorted(snapshot.items(), key=lambda kv: kv[1])[-_COOLDOWN_MAX:])
    _COOLDOWNS.clear()
    _COOLDOWNS.update(snapshot)


def _is_managed(repo_key: str) -> bool:
    try:
        from src.domains.mgmt.user.db import managed_repo_exists

        return bool(managed_repo_exists(repo_key))
    except Exception as e:
        log.warning(f"webhook reconcile: managed check failed ({repo_key}): {e}")
        return False


def rebuild_managed_webhook(repo_key: str, *, token_resolver=None,
                            webhook_url: str = "", operator: str = "") -> dict:
    from src.domains.mgmt.user.db import (
        _get_managed_webhook_id,
        add_managed_repo,
        clear_managed_repo_webhook_token,
        get_webhook_url,
        set_host_status,
    )
    from src.domains.mgmt.user.db import _rebuild_webhook_url_for_provider
    from src.domains.mgmt.user.repo_manager import (
        build_repo_webhook_with_candidates,
        get_hosting_provider_config,
        owner_webhook_mode,
        resolve_use_path_b,
    )
    from src.kernel.repo_key import parse_repo_key

    provider, owner, repo = parse_repo_key(repo_key)
    cfg = get_hosting_provider_config(provider)
    if not owner_webhook_mode(cfg, resolve_use_path_b(cfg, cfg.get("bot_token") or "")):
        raise WebhookAlignError(
            WEBHOOK_SECRET_NOT_APPLICABLE,
            "not owner-mode repo (path A webhook secret is the dialect token)")
    authority = webhook_url or get_webhook_url()
    if not authority:
        raise WebhookAlignError(WEBHOOK_URL_NOT_CONFIGURED, "webhook_url not configured")
    url = _rebuild_webhook_url_for_provider(authority, provider)
    old_id = _get_managed_webhook_id(repo_key)
    _resolver = token_resolver or _default_token_candidates
    _candidates = _candidate_tokens(_resolver, repo_key)
    if _github_without_admin(repo_key, cfg, _candidates):
        set_host_status(repo_key, ADMIN_REQUIRED_STATUS, ADMIN_REQUIRED_STEP,
                        "repository admin authorization required", touch=False)
        _record_outcome(provider, ADMIN_REQUIRED_STATUS)
        _audit_webhook_event("webhook.rebuild", {
            "repo_key": repo_key, "provider": provider,
            "action": ADMIN_REQUIRED_STATUS, "old_hook_id": int(old_id or 0),
            "operator": operator,
        })
        raise WebhookAlignError(WEBHOOK_ADMIN_REQUIRED,
                                "repository admin authorization required")
    if not _candidates:
        raise WebhookAlignError(WEBHOOK_NO_CREDENTIAL,
                                "no credential available (owner admin required)")
    try:
        built = build_repo_webhook_with_candidates(
            cfg, repo_key, owner, repo, url, int(old_id or 0), _candidates)
    except Exception as e:
        _reconcile_after_failed_build(repo_key, _candidates, url, e)
        _record_outcome(provider, "failed")
        _audit_webhook_event("webhook.rebuild", {
            "repo_key": repo_key, "provider": provider, "action": "failed",
            "old_hook_id": int(old_id or 0), "error": str(e)[:_ERR_TEXT_MAX],
            "operator": operator,
        })
        raise
    new_id, secret = built["hook_id"], built["secret"]
    add_managed_repo(repo_key, owner, repo, webhook_id=new_id,
                     webhook_secret=secret, webhook_url=url,
                     dev_scene=None, bot_username=None)
    clear_managed_repo_webhook_token(repo_key, provider)
    set_host_status(repo_key, "")
    _record_outcome(provider, "rebuilt")
    _audit_webhook_event("webhook.rebuild", {
        "repo_key": repo_key, "provider": provider, "action": "rebuilt",
        "old_hook_id": int(old_id or 0), "new_hook_id": new_id,
        "operator": operator,
    })
    return {"repo_key": repo_key, "webhook_id": new_id}



ALIGN_INTERVAL_SEC = 900

_INITIAL_DELAY_SEC = 15

ALIGN_LOCK_TTL_SEC = 4 * ALIGN_INTERVAL_SEC

_BG_TASKS: set = set()


def _align_batch_limit() -> int | None:
    raw = os.environ.get("WEBHOOK_ALIGN_BATCH", "").strip()
    if not raw:
        return None
    try:
        n = int(raw)
    except ValueError:
        raise ValueError(
            f"WEBHOOK_ALIGN_BATCH 非法值 {raw!r}：必须是正整数（接受 None=不限）"
        ) from None
    if n <= 0:
        raise ValueError(f"WEBHOOK_ALIGN_BATCH 非正值 {n}：必须是正整数")
    return n


def run_webhook_alignment_once(*, apply: bool = True, limit: int | None = None) -> dict:
    out = {"align": {}, "stale_cleared": {}, "reconcile": {}}
    if limit is None:
        limit = _align_batch_limit()
    from src.kernel.otel import feature_span as _feature_span

    with _feature_span("webhook.alignment.cycle", {"apply": bool(apply)}):
        return _run_webhook_alignment_stages(out, apply=apply, limit=limit)


def _run_webhook_alignment_stages(out: dict, *, apply: bool = True,
                                  limit: int | None = None) -> dict:
    try:
        out["align"] = align_webhook_secrets(apply=apply, limit=limit)
    except Exception as e:
        log.warning(f"webhook alignment cycle: align stage failed: {e}")
        out["align"] = {"error": str(e)[:_ERR_TEXT_MAX]}
    try:
        out["stale_cleared"] = clear_path_a_stale_secrets(apply=apply)
    except Exception as e:
        log.warning(f"webhook alignment cycle: stale-secret stage failed: {e}")
        out["stale_cleared"] = {"error": str(e)[:_ERR_TEXT_MAX]}
    if not apply:
        return out
    try:
        out["reconcile"] = reconcile_signature_rejects()
    except Exception as e:
        log.warning(f"webhook alignment cycle: reconcile stage failed: {e}")
        out["reconcile"] = {"error": str(e)[:_ERR_TEXT_MAX]}
    return out


async def _webhook_alignment_worker(interval: float = ALIGN_INTERVAL_SEC):
    from src.domains.runtime.public import distributed_lock
    from src.domains.mgmt.user.periodic_worker import run_blocking_cycle, run_periodic_loop

    async def _cycle():
        async with distributed_lock("webhook_alignment",
                                    ttl=int(max(ALIGN_LOCK_TTL_SEC, 4 * interval))) as acquired:
            if acquired:
                summary = await run_blocking_cycle(run_webhook_alignment_once)
                log.info(f"webhook alignment cycle: align={summary.get('align')} "
                         f"reconcile={summary.get('reconcile')}")

    await run_periodic_loop("webhook alignment worker", interval, _INITIAL_DELAY_SEC, _cycle)


def start_webhook_alignment_scheduler(interval: float = ALIGN_INTERVAL_SEC):
    from src.domains.mgmt.user.periodic_worker import start_periodic_task
    return start_periodic_task(
        "webhook-alignment",
        lambda: _webhook_alignment_worker(interval),
        _BG_TASKS,
        f"Webhook alignment scheduler (interval={interval}s)",
    )


async def stop_webhook_alignment_scheduler():
    from src.domains.mgmt.user.periodic_worker import stop_periodic_tasks
    await stop_periodic_tasks(_BG_TASKS, "Webhook alignment scheduler")
