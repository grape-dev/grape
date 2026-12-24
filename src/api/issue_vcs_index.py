from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from src.kernel.config import log
from src.kernel.issue_ident import native_issue_number
from src.kernel.repo_key import parse_repo_key

VCS_INDEX_TTL_SECONDS = 300
VCS_INDEX_FAILURE_TTL_SECONDS = 30
_MAX_PAGES = 200
_PER_PAGE = 100
_CONFIRM_LIMIT = 100
_CONFIRM_WORKERS = 8
_BACKFILL_SLEEP_SECONDS = 0.2

_cache: dict[str, tuple[float, Optional[frozenset]]] = {}
_refresh_cache: dict[str, tuple[float, dict]] = {}
_cache_lock = threading.Lock()


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()
        _refresh_cache.clear()


def _cached(repo_key: str) -> tuple[bool, Optional[frozenset]]:
    with _cache_lock:
        entry = _cache.get(repo_key)
    if not entry:
        return False, None
    expires_at, value = entry
    if time.monotonic() >= expires_at:
        with _cache_lock:
            _cache.pop(repo_key, None)
        return False, None
    return True, value


def _store(repo_key: str, value: Optional[frozenset]) -> None:
    ttl = VCS_INDEX_TTL_SECONDS if value is not None else VCS_INDEX_FAILURE_TTL_SECONDS
    with _cache_lock:
        _cache[repo_key] = (time.monotonic() + ttl, value)


def _store_refresh(repo_key: str, info: dict) -> None:
    ttl = VCS_INDEX_TTL_SECONDS if info.get("status") == "ok" else VCS_INDEX_FAILURE_TTL_SECONDS
    with _cache_lock:
        _refresh_cache[repo_key] = (time.monotonic() + ttl, info)


def _fetch_gitcode_numbers(owner: str, repo: str, token: str) -> Optional[set[int]]:
    from src.domains.mgmt.user.repo_manager import _req

    numbers: set[int] = set()
    page = 1
    while True:
        if page > _MAX_PAGES:
            return None
        url = (f"https://gitcode.com/api/v5/repos/{owner}/{repo}/issues"
               f"?state=all&page={page}&per_page={_PER_PAGE}")
        data = _req("GET", url, token=token)
        if not isinstance(data, list):
            return None
        for item in data:
            if not isinstance(item, dict):
                continue
            try:
                numbers.add(int(item.get("number")))
            except (TypeError, ValueError):
                continue
        if not data:
            break
        page += 1
    return numbers or None


def _fetch_github_numbers(owner: str, repo: str, token: str) -> Optional[set[int]]:
    from src.domains.mgmt.user.repo_manager import _github_req

    numbers: set[int] = set()
    page = 1
    while True:
        if page > _MAX_PAGES:
            return None
        url = (f"https://api.github.com/repos/{owner}/{repo}/issues"
               f"?state=all&page={page}&per_page={_PER_PAGE}")
        data = _github_req("GET", url, token=token)
        if not isinstance(data, list):
            return None
        for item in data:
            if not isinstance(item, dict):
                continue
            if item.get("pull_request"):
                continue
            try:
                numbers.add(int(item.get("number")))
            except (TypeError, ValueError):
                continue
        if not data:
            break
        page += 1
    return numbers or None


class _IndexPagingFailed(Exception):
    pass


def _iter_issue_items_via_port(provider: str, owner: str, repo: str, token: str):
    from src.domains.runtime.vcs.providers import module_for

    mod = module_for(provider)
    if mod is None:
        raise ValueError(f"provider {provider!r} 无资源 API 端口/平台卡，无法建立 issue 索引")
    seg_fn = getattr(mod, "repo_segment", None)
    if callable(seg_fn):
        repo_path = seg_fn(owner, repo)
    else:
        repo_path = f"repos/{owner}/{repo}"
    api_base = str(getattr(mod, "API_BASE", "") or "").rstrip("/")
    if not api_base:
        raise ValueError(f"provider {provider!r} 端口未声明 API_BASE，无法建立 issue 索引")
    page = 1
    while True:
        if page > _MAX_PAGES:
            raise _IndexPagingFailed(f"{provider}:{owner}/{repo} 超过 {_MAX_PAGES} 页上限")
        url = (f"{api_base}/{repo_path}/issues"
               f"?state=all&page={page}&per_page={_PER_PAGE}")
        data = mod.request("GET", url, token)
        if not isinstance(data, list):
            raise _IndexPagingFailed(f"{provider}:{owner}/{repo} page={page} 返回非列表")
        for item in data:
            if not isinstance(item, dict):
                continue
            if item.get("pull_request"):
                continue
            yield item
        if not data:
            break
        page += 1


def _fetch_numbers_via_port(provider: str, owner: str, repo: str,
                            token: str) -> Optional[set[int]]:
    numbers: set[int] = set()
    try:
        for item in _iter_issue_items_via_port(provider, owner, repo, token):
            try:
                numbers.add(int(item.get("number")))
            except (TypeError, ValueError):
                continue
    except _IndexPagingFailed:
        return None
    return numbers or None


def vcs_issue_numbers(repo_key: str) -> Optional[frozenset[int]]:
    hit, cached = _cached(repo_key)
    if hit:
        return cached

    provider, owner, repo = parse_repo_key(repo_key)
    result: Optional[frozenset[int]] = None
    try:
        from src.domains.mgmt.user.db import get_repo_token_for
        token = get_repo_token_for(repo_key) or ""
        if token:
            raw = _fetch_numbers_via_port(provider, owner, repo, token)
            result = frozenset(raw) if raw else None
        else:
            log.warning(
                f"issue_vcs_index: {repo_key} 无可用 token，issue 索引 fail-open（unknown）")
    except Exception as exc:
        log.warning(f"issue_vcs_index: {repo_key} fetch failed: {exc}, fail-open")
        result = None

    _store(repo_key, result)
    return result


def _confirm_missing(repo_key: str, numbers: list[int]) -> tuple[set[int], set[int]]:
    if len(numbers) > _CONFIRM_LIMIT:
        log.warning(
            f"issue_vcs_index: {repo_key} {len(numbers)} unresolved candidates "
            f"> {_CONFIRM_LIMIT}, fail-open (no bulk confirm)")
        return set(), set(numbers)
    confirmed: set[int] = set()
    unresolved: set[int] = set()
    breaker = None
    try:
        from src.domains.runtime.vcs import issue_poll_breaker as _breaker
        breaker = _breaker
        if breaker.blocked(repo_key)[0]:
            log.info(f"issue_vcs_index: {repo_key} vcs breaker active, "
                     f"{len(numbers)} candidates stay unresolved (fail-open, no soft delete)")
            return set(), set(numbers)
    except Exception as exc:
        log.debug(f"issue_vcs_index: breaker check skipped for {repo_key}: {exc}")
    try:
        from src.domains.runtime.pipeline.event_pipeline import fetch_issue_via_vcs
    except Exception as exc:
        log.warning(f"issue_vcs_index: import fetch_issue_via_vcs failed: {exc}")
        return set(), set(numbers)

    def _one(num: int):
        if breaker is not None:
            try:
                if breaker.blocked(repo_key)[0]:
                    return num, "unknown"
            except Exception:
                pass
        try:
            state, _ = fetch_issue_via_vcs(repo_key, num)
        except Exception:
            state = "unknown"
        return num, state

    workers = min(_CONFIRM_WORKERS, len(numbers)) or 1
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="vcs-confirm") as pool:
        for num, state in pool.map(_one, numbers):
            if state == "missing":
                confirmed.add(num)
            elif state != "exists":
                unresolved.add(num)
    return confirmed, unresolved


def _apply_existence(repo_key: str, numbers: frozenset[int]) -> Optional[frozenset[int]]:
    from src.domains.runtime import public as runtime_public

    try:
        rows = runtime_public.issue_vcs_index_rows_any(repo_key)
    except Exception as exc:
        log.warning(f"issue_vcs_index: {repo_key} read issue rows failed: {exc}")
        return None

    candidates: list[int] = []
    for row in rows:
        _id, _num, _exists, _checked = row
        try:
            _n_native = native_issue_number(_num)
            if _exists != 0 and _n_native not in numbers:
                candidates.append(_n_native)
        except (TypeError, ValueError):
            continue
    confirmed_missing, unresolved = _confirm_missing(repo_key, candidates)

    to_deleted: list[int] = []
    to_restored: list[int] = []
    to_stamp: list[int] = []
    for row in rows:
        _id, _num, _exists, _checked = row
        try:
            _num_int = native_issue_number(_num)
            exists = _num_int in numbers
        except (TypeError, ValueError):
            continue
        if not exists:
            if _exists != 0 and _num_int in confirmed_missing:
                to_deleted.append(_id)
        elif _exists == 0:
            to_restored.append(_id)
        elif not _checked:
            to_stamp.append(_id)

    if not (to_deleted or to_restored or to_stamp):
        return frozenset(unresolved)
    try:
        runtime_public.apply_issue_vcs_existence_any(to_deleted, to_restored, to_stamp)
    except Exception as exc:
        log.warning(f"issue_vcs_index: {repo_key} write back failed: {exc}")
        return None
    return frozenset(unresolved)


def _refresh_entry(repo_key: str) -> tuple[bool, dict | None]:
    with _cache_lock:
        entry = _refresh_cache.get(repo_key)
    if not entry:
        return False, None
    expires_at, info = entry
    return (time.monotonic() < expires_at), info


_refresh_inflight: set[str] = set()
_inflight_lock = threading.Lock()


def _refresh_repo(repo_key: str) -> dict:
    numbers = vcs_issue_numbers(repo_key)
    if numbers is None:
        info = {"status": "unavailable", "unresolved": frozenset()}
    else:
        unresolved = _apply_existence(repo_key, numbers)
        if unresolved is None:
            info = {"status": "unavailable", "unresolved": frozenset()}
        else:
            info = {"status": "ok", "unresolved": frozenset(unresolved)}
    _store_refresh(repo_key, info)
    return info


def _schedule_refresh(repo_key: str) -> bool:
    with _inflight_lock:
        if repo_key in _refresh_inflight:
            return False
        _refresh_inflight.add(repo_key)

    def _run() -> None:
        try:
            _refresh_repo(repo_key)
        except Exception as exc:
            log.warning(f"issue_vcs_index: background refresh failed {repo_key}: {exc}")
        finally:
            with _inflight_lock:
                _refresh_inflight.discard(repo_key)

    threading.Thread(target=_run, name=f"vcs-refresh-{repo_key}"[:64], daemon=True).start()
    return True


def refresh_vcs_existence(repo_keys: list[str]) -> dict[str, dict]:
    status: dict[str, dict] = {}
    for repo_key in repo_keys:
        if not repo_key:
            continue
        fresh, info = _refresh_entry(repo_key)
        if fresh and info is not None:
            status[repo_key] = info
            continue
        if info is not None:
            _schedule_refresh(repo_key)
            status[repo_key] = info
            continue
        status[repo_key] = _refresh_repo(repo_key)
    return status


def backfill_vcs_exists(repo_keys: Optional[list[str]] = None) -> dict:
    from src.domains.runtime import public as runtime_public

    if repo_keys is None:
        try:
            repo_keys = runtime_public.issue_vcs_backfill_repo_keys_any()
        except Exception as exc:
            log.warning(f"issue_vcs_index: backfill repo scan failed: {exc}")
            return {"repos": 0, "ok": 0, "unavailable": 0, "cards": 0}

    summary = {"repos": 0, "ok": 0, "unavailable": 0, "cards": 0}
    for repo_key in repo_keys:
        status = refresh_vcs_existence([repo_key])
        summary["repos"] += 1
        if (status.get(repo_key) or {}).get("status") == "ok":
            summary["ok"] += 1
        else:
            summary["unavailable"] += 1
        try:
            summary["cards"] += runtime_public.issue_vcs_checked_count_any(repo_key)
        except Exception as exc:
            log.debug(f"issue_vcs_index: card count skipped {repo_key}: {exc}")
        time.sleep(_BACKFILL_SLEEP_SECONDS)
    log.info(f"issue_vcs_index: backfill done {summary}")
    return summary
