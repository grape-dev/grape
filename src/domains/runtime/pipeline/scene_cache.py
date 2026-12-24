from __future__ import annotations

import threading
import time

from src.kernel.scene_cache_defaults import SCENE_CACHE_TTL_SECONDS as _SCENE_CACHE_TTL
_SCENE_CACHE: dict[tuple, tuple] = {}
_SCENE_CACHE_LOCK = threading.Lock()


def _cache_get(key: tuple):
    now = time.time()
    with _SCENE_CACHE_LOCK:
        entry = _SCENE_CACHE.get(key)
        if entry is None:
            return False, None
        if entry[1] > now:
            return True, entry[0]
        del _SCENE_CACHE[key]
    return False, None


def _cache_put(key: tuple, value):
    with _SCENE_CACHE_LOCK:
        _SCENE_CACHE[key] = (value, time.time() + _SCENE_CACHE_TTL)


def invalidate_scene_cache(scene_id: str = "", repo_key: str = ""):
    with _SCENE_CACHE_LOCK:
        if not scene_id and not repo_key:
            _SCENE_CACHE.clear()
            return
        doomed = []
        for key in _SCENE_CACHE:
            kind = key[0] if key else ""
            if kind == "pr_sub_scenes":
                if repo_key and key[1] == repo_key:
                    doomed.append(key)
                continue
            if kind in ("nodes_any", "active_nodes"):
                _scene, _repo = key[1], key[2]
                if scene_id and repo_key:
                    if _scene == scene_id and _repo == repo_key:
                        doomed.append(key)
                elif repo_key:
                    if _repo == repo_key:
                        doomed.append(key)
                elif scene_id:
                    if _scene == scene_id:
                        doomed.append(key)
        for key in doomed:
            del _SCENE_CACHE[key]


def scene_nodes_any(repo_key: str, scene_id: str):
    key = ("nodes_any", scene_id, repo_key)
    hit, value = _cache_get(key)
    if hit:
        return value
    from src.domains.mgmt import public as _mgmt
    value = _mgmt.scene_nodes_any(repo_key, scene_id)
    _cache_put(key, value)
    return value


def list_pr_subscription_scenes_any(repo_key: str):
    key = ("pr_sub_scenes", repo_key)
    hit, value = _cache_get(key)
    if hit:
        return value
    from src.domains.mgmt import public as _mgmt
    value = _mgmt.list_pr_subscription_scenes_any(repo_key)
    _cache_put(key, value)
    return value


def scene_active_nodes_any(repo_key: str, scene_id: str):
    key = ("active_nodes", scene_id, repo_key)
    hit, value = _cache_get(key)
    if hit:
        return value
    from src.domains.mgmt import public as _mgmt
    value = _mgmt.scene_active_nodes_any(repo_key, scene_id)
    _cache_put(key, value)
    return value
