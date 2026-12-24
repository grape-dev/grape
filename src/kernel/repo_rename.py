from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict

from src.kernel.config import log

_RENAME_TTL_SECONDS = float(os.environ.get("GRAPE_REPO_RENAME_TTL_SECONDS", "86400") or 86400)
_RENAME_CACHE_MAX = int(os.environ.get("GRAPE_REPO_RENAME_CACHE_MAX", "2000") or 2000)

_LOCK = threading.Lock()
_BY_NAME: "OrderedDict[tuple[str, str], tuple[str, str, float]]" = OrderedDict()
_BY_ID: "OrderedDict[tuple[str, str], tuple[str, float]]" = OrderedDict()


def _norm_provider(provider: str) -> str:
    return str(provider or "").strip().lower()


def _split_full_name(name: str) -> tuple[str, str]:
    raw = str(name or "").strip()
    if not raw:
        return "", ""
    provider = ""
    if ":" in raw:
        provider, _, raw = raw.partition(":")
        provider = provider.strip().lower()
        raw = raw.strip()
    if "/" not in raw:
        return "", ""
    owner, _, repo = raw.partition("/")
    if not owner.strip() or not repo.strip():
        return "", ""
    return provider, f"{owner.strip()}/{repo.strip()}"


def _prune_locked(now: float) -> None:
    if _RENAME_TTL_SECONDS <= 0:
        return
    for store in (_BY_NAME, _BY_ID):
        for key in [k for k, v in store.items() if now - v[-1] > _RENAME_TTL_SECONDS]:
            store.pop(key, None)
    while len(_BY_NAME) > _RENAME_CACHE_MAX:
        _BY_NAME.popitem(last=False)
    while len(_BY_ID) > _RENAME_CACHE_MAX:
        _BY_ID.popitem(last=False)


def remember_rename(provider: str, repo_id, old_full_name: str, new_full_name: str,
                    source: str = "") -> bool:
    prov = _norm_provider(provider)
    old = str(old_full_name or "").strip()
    new = str(new_full_name or "").strip()
    rid = str(repo_id or "").strip()
    if not prov or not old or not new or "/" not in old or "/" not in new:
        return False
    if old.lower() == new.lower():
        return False
    now = time.time()
    with _LOCK:
        _prune_locked(now)
        _BY_NAME[(prov, old.lower())] = (new, rid, now)
        _BY_NAME.move_to_end((prov, old.lower()))
        if rid:
            _BY_ID[(prov, rid)] = (new, now)
            _BY_ID.move_to_end((prov, rid))
    log.info(f"repo_rename: recorded {prov}:{old} -> {prov}:{new}"
             + (f" (id={rid})" if rid else "") + (f" source={source}" if source else ""))
    return True


def canonical_full_name(provider: str, full_name: str) -> str:
    prov = _norm_provider(provider)
    full = str(full_name or "").strip()
    if not prov or not full:
        inline_prov, inline_full = _split_full_name(full)
        if not inline_prov:
            return ""
        prov, full = inline_prov, inline_full
    if "/" not in full:
        return ""
    now = time.time()
    with _LOCK:
        _prune_locked(now)
        hit = _BY_NAME.get((prov, full.lower()))
    if not hit:
        return ""
    new, _rid, ts = hit
    if _RENAME_TTL_SECONDS > 0 and now - ts > _RENAME_TTL_SECONDS:
        return ""
    return new


def full_name_for_id(provider: str, repo_id) -> str:
    prov = _norm_provider(provider)
    rid = str(repo_id or "").strip()
    if not prov or not rid:
        return ""
    now = time.time()
    with _LOCK:
        _prune_locked(now)
        hit = _BY_ID.get((prov, rid))
    if not hit:
        return ""
    new, ts = hit
    if _RENAME_TTL_SECONDS > 0 and now - ts > _RENAME_TTL_SECONDS:
        return ""
    return new


def canonical_repo_key(repo_key: str, new_full_name: str = "") -> str:
    prov, full = _split_full_name(repo_key)
    if not prov or not full:
        return ""
    new = str(new_full_name or "").strip() or canonical_full_name(prov, full)
    if not new or "/" not in new:
        return ""
    if new.lower() == full.lower():
        return ""
    return f"{prov}:{new}"


def reset() -> None:
    with _LOCK:
        _BY_NAME.clear()
        _BY_ID.clear()
