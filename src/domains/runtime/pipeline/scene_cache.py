"""场景节点 JSON 的进程内 TTL 缓存（Issue #7100 R1）。

QA skill 解析、PR 订阅匹配、PR 重派各自多次调用 mgmt 场景表；场景配置是低频写、
高频读，逐次解析 nodes_json 会成为流水线热点。本模块把各访问器统一到同一个
进程内缓存，语义按调用方原口径分别保留：

- ``scene_nodes_any``：单场景，**不过滤 is_active**（QA skill 账面口径）；
- ``list_pr_subscription_scenes_any``：整仓多条 ``(scene_id, nodes_json, adv_opts)``；
- ``scene_active_nodes_any``：单场景，**仅在用**（PR 重派判定）。

各口径不可合并：单场景两口径只差 is_active 过滤，批量口径是仓库级结果，任何
"统一成单一值"的收敛都会改变命中集合，属行为变更。缓存键用 ``kind`` 前缀隔离。

失效沿用 ``pipeline_config._SCENE_CACHE`` 的取舍：写路径经
``invalidate_scene_cache`` 立即失效，TTL 60s 兜底覆盖其它进程的自有缓存。
``use_cache=False`` 供"必须读此刻真实配置"的调用方逃生。
"""
from __future__ import annotations

import threading
import time

# TTL 由 kernel 单点持有（mgmt 与 runtime 两份缓存同生命周期，避免双源漂移，
# 也避免 runtime 顶层 import mgmt 私有常量形成双向依赖）。
from src.kernel.scene_cache_defaults import SCENE_CACHE_TTL_SECONDS as _SCENE_CACHE_TTL
# key -> (value, expiry_ts)。key 首元素是按过滤口径区分的 kind，避免同场景不同口径互相覆盖。
_SCENE_CACHE: dict[tuple, tuple] = {}
_SCENE_CACHE_LOCK = threading.Lock()
# 底层 mgmt 访问器的真实调用次数（缓存未命中才 +1）。供守卫用例断言各访问器共享同一缓存。
_PARSE_COUNT = 0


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


def _note_parse():
    global _PARSE_COUNT
    with _SCENE_CACHE_LOCK:
        _PARSE_COUNT += 1


def scene_cache_stats() -> int:
    """底层解析次数（缓存未命中次数）。守卫用例以此证明各访问器走同一份缓存。"""
    with _SCENE_CACHE_LOCK:
        return _PARSE_COUNT


def reset_scene_cache_stats() -> None:
    global _PARSE_COUNT
    with _SCENE_CACHE_LOCK:
        _PARSE_COUNT = 0


def invalidate_scene_cache(scene_id: str = "", repo_key: str = ""):
    """写路径精确失效，语义对齐 ``pipeline_config.invalidate_scene_cache``。

    - scene_id + repo_key：失效该场景的单场景键（含两口径）与该仓库的批量键；
    - 仅 repo_key：失效该仓库全部键（含批量口径）；
    - 仅 scene_id：失效该场景的单场景键；
    - 都不给：全清（安全兜底）。

    批量口径（``pr_sub_scenes``）不受 scene_id 约束：单场景写路径同样会改变该仓
    订阅匹配结果，故只要 repo_key 命中即一并失效。
    """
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


def scene_nodes_any(repo_key: str, scene_id: str, use_cache: bool = True):
    """单场景 nodes_json，不过滤 is_active（逐字节等同于 mgmt 同名额）。

    无行返回 None；行存在但 nodes_json 为空时返回空串（与原访问器一致）。
    """
    key = ("nodes_any", scene_id, repo_key)
    if use_cache:
        hit, value = _cache_get(key)
        if hit:
            return value
    from src.domains.mgmt import public as _mgmt
    _note_parse()
    value = _mgmt.scene_nodes_any(repo_key, scene_id)
    if use_cache:
        _cache_put(key, value)
    return value


def list_pr_subscription_scenes_any(repo_key: str, use_cache: bool = True):
    """整仓启用 PR 订阅且在用场景的 ``(scene_id, nodes_json, advanced_options)`` 列表。"""
    key = ("pr_sub_scenes", repo_key)
    if use_cache:
        hit, value = _cache_get(key)
        if hit:
            return value
    from src.domains.mgmt import public as _mgmt
    _note_parse()
    value = _mgmt.list_pr_subscription_scenes_any(repo_key)
    if use_cache:
        _cache_put(key, value)
    return value


def scene_active_nodes_any(repo_key: str, scene_id: str, use_cache: bool = True):
    """在用场景的 ``(scene_id, nodes_json)``；无行或已停用返回 None。"""
    key = ("active_nodes", scene_id, repo_key)
    if use_cache:
        hit, value = _cache_get(key)
        if hit:
            return value
    from src.domains.mgmt import public as _mgmt
    _note_parse()
    value = _mgmt.scene_active_nodes_any(repo_key, scene_id)
    if use_cache:
        _cache_put(key, value)
    return value
