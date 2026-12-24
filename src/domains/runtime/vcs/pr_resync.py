from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict

from src.kernel.config import log
from src.domains.runtime.engine.a2a_sha_authority import DELIVERY_SHA_SOURCE_API

_ZERO_SHA = "0" * 40

_DEFAULT_TTL_SECONDS = 300.0


def push_tip_ttl_seconds() -> float:
    raw = os.environ.get("GRAPE_PR_PUSH_TIP_TTL")
    if not raw:
        return _DEFAULT_TTL_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_TTL_SECONDS
    return value if value > 0 else _DEFAULT_TTL_SECONDS


_DEFAULT_CACHE_MAX_ENTRIES = 4096


def _cache_max_entries() -> int:
    raw = os.environ.get("GRAPE_PR_CACHE_MAX_ENTRIES")
    if not raw:
        return _DEFAULT_CACHE_MAX_ENTRIES
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return _DEFAULT_CACHE_MAX_ENTRIES
    return value if value > 0 else _DEFAULT_CACHE_MAX_ENTRIES


class _BoundedTTLCache:

    __slots__ = ("_data",)

    def __init__(self) -> None:
        self._data = OrderedDict()

    def put(self, key: str, expires_at: float, value) -> None:
        data = self._data
        now = time.monotonic()
        for k in [k for k, (e, _v) in data.items() if e <= now]:
            data.pop(k, None)
        data[key] = (expires_at, value)
        data.move_to_end(key)
        max_entries = _cache_max_entries()
        while len(data) > max_entries:
            data.popitem(last=False)

    def get(self, key: str):
        entry = self._data.get(key)
        if not entry:
            return None
        expires_at, value = entry
        if time.monotonic() >= expires_at:
            self._data.pop(key, None)
            return None
        self._data.move_to_end(key)
        return value

    def keys(self):
        return list(self._data.keys())

    def drop_prefix(self, prefix: str) -> None:
        for k in [k for k in self._data if k.startswith(prefix)]:
            self._data.pop(k, None)

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return len(self._data)


_TIP_LOCK = threading.Lock()
_TIPS = _BoundedTTLCache()
_BRANCH_LOCK = threading.Lock()
_BRANCH_TIPS = _BoundedTTLCache()
_CONTEXT_LOCK = threading.Lock()
_CONTEXTS = _BoundedTTLCache()
_PR_HEAD_LOCK = threading.Lock()
_PR_HEADS = _BoundedTTLCache()
_DEFAULT_PR_HEAD_LIVE_TTL = 300.0
_DEFAULT_PR_HEAD_DEGRADED_TTL = 15.0


from src.kernel.env_values import env_positive_float as _env_positive_float


def pr_head_authority_ttl_seconds(live: bool) -> float:
    if live:
        return _env_positive_float("GRAPE_PR_HEAD_AUTHORITY_TTL",
                                   _DEFAULT_PR_HEAD_LIVE_TTL)
    if os.environ.get("GRAPE_PR_HEAD_AUTHORITY_DEGRADED_TTL"):
        return _env_positive_float("GRAPE_PR_HEAD_AUTHORITY_DEGRADED_TTL",
                                   _DEFAULT_PR_HEAD_DEGRADED_TTL)
    if os.environ.get("GRAPE_PR_RESYNC_DEGRADE_TTL"):
        return _env_positive_float("GRAPE_PR_RESYNC_DEGRADE_TTL",
                                   _DEFAULT_PR_HEAD_DEGRADED_TTL)
    return _env_positive_float("GRAPE_PR_HEAD_AUTHORITY_TTL",
                               _DEFAULT_PR_HEAD_LIVE_TTL) * (
        _DEFAULT_PR_HEAD_DEGRADED_TTL / _DEFAULT_PR_HEAD_LIVE_TTL)


def clear_pr_head_authority_cache() -> None:
    with _PR_HEAD_LOCK:
        _PR_HEADS.clear()


def _invalidate_pr_head_authority(repo_key: str) -> None:
    with _PR_HEAD_LOCK:
        _PR_HEADS.drop_prefix(f"{_clean(repo_key)}|#")


def _clean(value) -> str:
    return str(value or "").strip()


def _is_zero(sha: str) -> bool:
    sha = _clean(sha)
    return bool(sha) and set(sha) <= {"0"}


def push_branch(payload: dict) -> str:
    if not isinstance(payload, dict):
        return ""
    raw = _clean(payload.get("branch"))
    if not raw:
        raw = _clean(payload.get("ref"))
        if raw.startswith("refs/heads/"):
            raw = raw[len("refs/heads/"):]
        elif raw.startswith("refs/"):
            return ""
    return raw


def push_head_sha(payload: dict) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in ("after", "head", "checkout_sha", "new_sha"):
        sha = _clean(payload.get(key))
        if sha:
            return sha
    oa = payload.get("object_attributes") or {}
    if isinstance(oa, dict):
        last = oa.get("last_commit") or {}
        if isinstance(last, dict):
            return _clean(last.get("id"))
    return ""


def push_is_deletion(payload: dict) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get("deleted") is True:
        return True
    return _is_zero(push_head_sha(payload))


def push_requires_pr_resync(payload: dict, recorded_head_sha: str) -> bool:
    if not push_branch(payload) or push_is_deletion(payload):
        return False
    after = push_head_sha(payload)
    if not after:
        return False
    recorded = _clean(recorded_head_sha)
    if not recorded:
        return True
    return recorded != after


SNAPSHOT_TIP_SOURCE = "cache"
HEAD_SHA_SOURCE_REMOTE_TIP = "remote_branch_tip"
HEAD_SHA_SOURCE_SNAPSHOT_STALE = "provider_snapshot_stale"
HEAD_SHA_SOURCE_TIP_UNRESOLVED = "head_tip_unresolved"


def head_sync_fields(recorded_sha: str, remote_sha: str, head_ref: str = "",
                     branch_exists: bool = True, tip_source: str = "") -> dict:
    recorded = _clean(recorded_sha)
    remote = _clean(remote_sha)
    if not branch_exists:
        return {
            "head_stale": True,
            "head_stale_reason": "head_branch_missing",
            "head_branch": head_ref,
            "recorded_head_sha": recorded,
            "remote_head_sha": remote,
        }
    if remote and recorded and remote != recorded:
        reason = (HEAD_SHA_SOURCE_SNAPSHOT_STALE
                  if _clean(tip_source) == SNAPSHOT_TIP_SOURCE
                  else "head_sha_mismatch")
        return {
            "head_stale": True,
            "head_stale_reason": reason,
            "head_branch": head_ref,
            "recorded_head_sha": recorded,
            "remote_head_sha": remote,
        }
    if recorded and _clean(tip_source) == SNAPSHOT_TIP_SOURCE:
        return {
            "head_stale": True,
            "head_stale_reason": HEAD_SHA_SOURCE_SNAPSHOT_STALE,
            "head_branch": head_ref,
            "recorded_head_sha": recorded,
            "remote_head_sha": remote or recorded,
        }
    return {}


def apply_head_sync(detail: dict, remote_sha: str, head_ref: str = "",
                    branch_exists: bool = True, tip_source: str = "") -> dict:
    if not isinstance(detail, dict):
        return detail
    head = detail.get("head")
    if not isinstance(head, dict):
        return detail
    head = dict(head)
    detail["head"] = head
    recorded = _clean(head.get("sha"))
    ref = _clean(head.get("ref")) or _clean(head_ref)
    fields = head_sync_fields(recorded, remote_sha, ref, branch_exists, tip_source)
    if not fields:
        return detail
    stale = dict(fields)
    detail["stale"] = stale
    reason = fields.get("head_stale_reason")
    if reason == "head_sha_mismatch":
        head["sha"] = _clean(remote_sha)
        detail["head_sha_refreshed"] = True
        detail["head_sha_source"] = HEAD_SHA_SOURCE_REMOTE_TIP
        detail["recorded_head_sha"] = recorded
        detail["resync_hint"] = (
            "head.sha 与远端分支 tip 不一致，已按远端 tip 重解析；"
            "如需 provider 侧 mergeable/commits 一并刷新，调用 pulls refresh。")
    elif reason == HEAD_SHA_SOURCE_SNAPSHOT_STALE:
        detail["not_resynced"] = True
        detail["head_sha_source"] = HEAD_SHA_SOURCE_SNAPSHOT_STALE
        detail["recorded_head_sha"] = recorded
        detail["remote_head_sha"] = _clean(remote_sha)
        detail["head_stale_reason"] = HEAD_SHA_SOURCE_SNAPSHOT_STALE
        detail["resync_hint"] = (
            "仅取到缓存快照，未确认远端分支 tip；head.sha 保留记录值，"
            "remote_head_sha 为快照值，请稍后重试或调用 pulls refresh。")
    else:
        detail["not_resynced"] = True
        detail["resync_hint"] = (
            "远端 head 分支不存在或无法解析，head.sha 为快照值；请核对分支后重试。")
    return detail


def mark_head_unresolved(detail: dict) -> dict:
    if not isinstance(detail, dict):
        return detail
    detail["not_resynced"] = True
    detail["head_sha_source"] = HEAD_SHA_SOURCE_TIP_UNRESOLVED
    detail["head_stale_reason"] = HEAD_SHA_SOURCE_TIP_UNRESOLVED
    head = detail.get("head")
    if isinstance(head, dict):
        detail["recorded_head_sha"] = _clean(head.get("sha"))
    detail["remote_head_sha"] = ""
    detail["resync_hint"] = (
        "无法解析远端 head 分支 tip，head.sha 为快照值；请核对分支后重试，"
        "或调用 pulls refresh。")
    return detail


def resolve_pr_subscription_head(repo_key: str, pr_number, recorded_sha: str = "",
                                 head_ref: str = "") -> dict:
    recorded = _clean(recorded_sha)
    ref = _clean(head_ref)
    try:
        n = int(str(pr_number or "").strip().lstrip("#"))
    except (TypeError, ValueError):
        return {"sha": recorded, "ref": ref, "live": False,
                "source": "payload:degraded:invalid_pr_number", "stale": {}}
    if n <= 0:
        return {"sha": recorded, "ref": ref, "live": False,
                "source": "payload:degraded:invalid_pr_number", "stale": {}}
    cache_key = f"{_context_key(repo_key, n)}|{recorded}"
    with _PR_HEAD_LOCK:
        cached = _PR_HEADS.get(cache_key)
    if not isinstance(cached, dict):
        try:
            from src.domains.runtime.engine.repogit import resolve_pr_head_from_api
            live = resolve_pr_head_from_api(repo_key, n) or {}
        except Exception as e:
            live = {"sha": "", "ref": "", "reason": f"pr_query_failed: {e}"}
        cached = {
            "live": bool(_clean(live.get("sha"))),
            "sha": _clean(live.get("sha")),
            "ref": _clean(live.get("ref")),
            "reason": _clean(live.get("reason")),
        }
        ttl = pr_head_authority_ttl_seconds(cached["live"])
        if ttl > 0:
            with _PR_HEAD_LOCK:
                _PR_HEADS.put(cache_key, time.monotonic() + ttl, dict(cached))
    if cached.get("live"):
        live_sha = _clean(cached.get("sha"))
        live_ref = _clean(cached.get("ref")) or ref
        synced = apply_head_sync({"head": {"sha": recorded, "ref": live_ref}},
                                 live_sha, live_ref, True)
        return {"sha": _clean((synced.get("head") or {}).get("sha")) or live_sha,
                "ref": live_ref, "live": True, "source": DELIVERY_SHA_SOURCE_API,
                "stale": synced.get("stale") or {}}
    reason = _clean(cached.get("reason")) or "no_head_sha"
    return {"sha": recorded, "ref": ref, "live": False,
            "source": f"payload:degraded:{reason}", "stale": {}}


def _tip_key(repo_key: str, branch: str) -> str:
    return f"{_clean(repo_key)}|{_clean(branch)}"


def note_push_event(repo_key: str, payload: dict) -> dict:
    branch = push_branch(payload)
    sha = push_head_sha(payload)
    out = {"branch": branch, "head_sha": sha, "recorded": False,
           "resync_required": None}
    if not branch or not sha or push_is_deletion(payload):
        return out
    out["resync_required"] = push_requires_pr_resync(payload, "")
    now = time.monotonic()
    with _TIP_LOCK:
        _TIPS.put(_tip_key(repo_key, branch), now + push_tip_ttl_seconds(), sha)
    _invalidate_pull_contexts(repo_key)
    _invalidate_pr_head_authority(repo_key)
    out["recorded"] = True
    log.info(f"PR resync: push tip recorded repo={repo_key} branch={branch} "
             f"sha={sha[:12]}")
    return out


def push_tip(repo_key: str, branch: str) -> str:
    if not branch:
        return ""
    key = _tip_key(repo_key, branch)
    with _TIP_LOCK:
        sha = _TIPS.get(key)
        return sha or ""


def clear_push_tips() -> None:
    with _TIP_LOCK:
        _TIPS.clear()



def remember_branch_tip(repo_key: str, branch: str, sha: str) -> None:
    if not branch or not sha:
        return
    key = _tip_key(repo_key, branch)
    with _BRANCH_LOCK:
        _BRANCH_TIPS.put(key, time.monotonic() + push_tip_ttl_seconds(), _clean(sha))


def cached_branch_tip(repo_key: str, branch: str) -> str:
    if not branch:
        return ""
    key = _tip_key(repo_key, branch)
    with _BRANCH_LOCK:
        sha = _BRANCH_TIPS.get(key)
        return sha or ""


def clear_branch_tips() -> None:
    with _BRANCH_LOCK:
        _BRANCH_TIPS.clear()


def _context_key(repo_key: str, number) -> str:
    return f"{_clean(repo_key)}|#{_clean(number)}"


def remember_pull_context(repo_key: str, number, ctx: dict | None) -> None:
    if not isinstance(ctx, dict) or not ctx or ctx.get("unknown"):
        return
    with _CONTEXT_LOCK:
        _CONTEXTS.put(_context_key(repo_key, number),
                      time.monotonic() + push_tip_ttl_seconds(), dict(ctx))


def cached_pull_context(repo_key: str, number) -> dict | None:
    key = _context_key(repo_key, number)
    with _CONTEXT_LOCK:
        ctx = _CONTEXTS.get(key)
        return dict(ctx) if ctx is not None else None


def _invalidate_pull_contexts(repo_key: str) -> None:
    with _CONTEXT_LOCK:
        _CONTEXTS.drop_prefix(f"{_clean(repo_key)}|#")


def clear_pull_contexts() -> None:
    with _CONTEXT_LOCK:
        _CONTEXTS.clear()
