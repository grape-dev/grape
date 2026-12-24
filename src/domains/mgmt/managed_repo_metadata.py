from __future__ import annotations

import concurrent.futures
import os
import threading
import time

from src.kernel.config import log

TTL_ENV = "GRAPE_MANAGED_REPO_META_TTL_SECONDS"

_MANAGED_META_TTL_DEFAULT_S = 300.0
_MANAGED_META_CACHE_MAX = 4096
_MANAGED_META_FETCH_TIMEOUT_S = 5

_bad_env_warned: set[str] = set()

refreshed_at: dict[str, float] = {}
_lock = threading.Lock()

_guard = threading.Lock()
_inflight = False
_done = threading.Event()
_done.set()
_executor: "concurrent.futures.ThreadPoolExecutor | None" = None


def _ttl_seconds() -> float:
    raw = (os.environ.get(TTL_ENV) or "").strip()
    if not raw:
        return _MANAGED_META_TTL_DEFAULT_S
    try:
        return float(raw)
    except ValueError:
        if raw not in _bad_env_warned:
            _bad_env_warned.add(raw)
            log.warning(f"managed metadata refresh: invalid {TTL_ENV}={raw!r}, "
                        f"fallback {_MANAGED_META_TTL_DEFAULT_S:g}s")
        return _MANAGED_META_TTL_DEFAULT_S


def _is_stale(repo_key: str, now: float) -> bool:
    ttl = _ttl_seconds()
    if ttl <= 0:
        return True
    with _lock:
        ts = refreshed_at.get(repo_key)
    return ts is None or now - ts > ttl


def _mark_refreshed(repo_key: str, now: float) -> None:
    with _lock:
        refreshed_at[repo_key] = now
        if len(refreshed_at) > _MANAGED_META_CACHE_MAX:
            ordered = sorted(refreshed_at.items(), key=lambda kv: kv[1])
            for key, _ in ordered[:len(ordered) // 2]:
                refreshed_at.pop(key, None)


def refresh(user: dict, repos: list[dict]) -> None:
    if not repos:
        return
    from src.kernel.repo_key import parse_repo_key, repo_address
    from src.domains.runtime.public import VcsApiClient, list_vcs_platforms
    from src.domains.mgmt.user import db as user_db

    username = str(user.get("username") or "")
    if not username:
        try:
            from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
            username = (get_grape_account_by_id(str(user.get("id") or "")) or {}).get("username", "") or ""
        except Exception:
            username = ""
    user_id = user.get("id") or 0
    try:
        known_platforms = set(list_vcs_platforms())
    except Exception:
        known_platforms = set()

    token_cache: dict[str, str] = {}
    now = time.time()
    for r in repos:
        repo_key = r.get("repo_key") or ""
        if not repo_key or not _is_stale(repo_key, now):
            continue
        provider, owner, repo_name = parse_repo_key(repo_key)
        if not owner or not repo_name:
            _mark_refreshed(repo_key, now)
            continue
        _, _addr_owner, _slug = repo_address(r)
        if _slug and (str(r.get("repo_name") or "") != _slug
                      or str(r.get("repo_owner") or "") != _addr_owner):
            try:
                _ok = user_db.update_managed_repo_metadata(
                    repo_key, _addr_owner, _slug, f"{_addr_owner}/{_slug}")
            except Exception as e:
                _ok = False
                log.warning(f"managed metadata refresh: repair repo_name failed for {repo_key}: {e}")
            if _ok:
                r["repo_owner"] = _addr_owner
                r["repo_name"] = _slug
                log.info(f"managed metadata refresh: repaired repo_name -> slug for {repo_key}")
            else:
                log.warning(f"managed metadata refresh: repair not persisted for {repo_key}")
        if known_platforms and provider not in known_platforms:
            _mark_refreshed(repo_key, now)
            continue
        if provider not in token_cache:
            from src.domains.mgmt.routes.repos import _probe_repo_token
            token_cache[provider] = _probe_repo_token(username, user_id, provider)
        token = token_cache[provider]
        if not token:
            _mark_refreshed(repo_key, now)
            continue
        try:
            info = VcsApiClient(provider, token, owner, repo_name).get_repo_info(
                timeout=_MANAGED_META_FETCH_TIMEOUT_S) or {}
        except Exception as e:
            log.warning(f"managed metadata refresh: get_repo_info failed for {repo_key}: {e}")
            _mark_refreshed(repo_key, now)
            continue
        if not isinstance(info, dict) or info.get("error"):
            _mark_refreshed(repo_key, now)
            continue

        new_full = str(info.get("full_name") or "").strip()
        if not new_full:
            new_full = str(info.get("path_with_namespace") or "").strip()
        new_name = ""
        if not new_full:
            _mark_refreshed(repo_key, now)
            continue
        new_owner, _, new_repo = new_full.rpartition("/")
        new_name = new_repo
        if not new_owner or not new_repo:
            _mark_refreshed(repo_key, now)
            continue

        current_full = str(r.get("full_name") or "").strip()
        stored_name = str(r.get("repo_name") or "")
        if new_full == current_full and new_name == stored_name:
            _mark_refreshed(repo_key, now)
            continue

        if user_db.update_managed_repo_metadata(repo_key, new_owner, new_name, new_full):
            r["repo_owner"] = new_owner
            r["repo_name"] = new_name
            r["full_name"] = new_full
            try:
                from src.kernel import repo_rename
                repo_rename.remember_rename(
                    provider, info.get("id") or "", current_full, new_full,
                    source="managed_list_refresh")
            except Exception as e:
                log.debug(f"managed metadata refresh: rename cache write skipped: {e}")
        _mark_refreshed(repo_key, now)


def _run(user: dict, repos: list[dict]) -> None:
    global _inflight
    try:
        refresh(user, repos)
    except Exception as e:
        log.warning(f"managed metadata refresh: background task failed: {e}")
    finally:
        with _guard:
            _inflight = False
            _done.set()


def wait(timeout: float = 0) -> bool:
    with _guard:
        event = _done
        if not _inflight:
            return True
    return event.wait(timeout)


def schedule(user: dict, repos: list[dict]) -> None:
    global _inflight, _executor
    if not repos:
        return
    with _guard:
        if _inflight:
            return
        _inflight = True
        _done.clear()
        if _executor is None:
            _executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="managed-repo-meta-refresh")
        executor = _executor
    try:
        executor.submit(_run, user, [dict(r) for r in repos])
    except Exception as e:
        log.warning(f"managed metadata refresh: schedule failed: {e}")
        with _guard:
            _inflight = False
            _done.set()
            if _executor is executor:
                _executor = None
