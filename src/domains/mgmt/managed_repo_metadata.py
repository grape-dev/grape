"""托管仓库元数据后台刷新（Issue #6277 / PR #3462 审查 CS1-01）。

从 ``routes/repos.py`` 拆出的独立模块：列表请求只登记后台单飞任务，由常驻单线程
执行器按仓库当前名向 VCS 拉取最新 name/full_name，命中改名时回写本地展示字段。

设计边界（与拆分前一致）：
- 只更新 name/full_name，不动 repo_key 主键与 webhook/凭据，避免列表查询触发跨域迁移；
- 失败 fail-open（单个仓库查询/回写失败不影响列表，回退本地缓存旧值）；
- 进程内单飞：已有刷新在队/在飞时后续请求直接跳过。

env：``GRAPE_MANAGED_REPO_META_TTL_SECONDS``（默认 300s；0 = 每次请求都刷新；
非法值回退默认并告警一次，不在 import 期把模块打死）。
"""
from __future__ import annotations

import concurrent.futures
import os
import threading
import time

from src.kernel.config import log

TTL_ENV = "GRAPE_MANAGED_REPO_META_TTL_SECONDS"

# 300 沿用同域 repo_bot_status 探活缓存 TTL 的 300s 档位（GRAPE_BOT_TOKEN_PROBE_TTL），
# 属同量级上游读取缓存窗口，非本路径的实测值；env 可覆盖。
_MANAGED_META_TTL_DEFAULT_S = 300.0
# 刷新时间表的防御性上界（进程内内存封顶，非业务语义）：超限按刷新时间淘汰最旧一半。
# 4096 与同域路由层既有进程内字典上界同档位（routes/settings.py::_SUBMIT_HITS_MAX_KEYS、
# user/webhook_alignment.py::_COOLDOWN_MAX），非本路径的实测最终值。
_MANAGED_META_CACHE_MAX = 4096
# 单仓元数据拉取请求超时（秒）：与 runtime/vcs issue_poll_breaker 的 /repos 探测
# 同口径（PROBE_TIMEOUT_SECONDS=5：批量 8 并发实测正常响应 <1s，留 3 倍抖动余量）。
_MANAGED_META_FETCH_TIMEOUT_S = 5

_bad_env_warned: set[str] = set()

refreshed_at: dict[str, float] = {}
_lock = threading.Lock()

# 后台刷新的进程内单飞状态：请求只入队，由常驻单线程执行器落地，避免读路径
# 同步访问上游，也避免每次请求新建线程。
_guard = threading.Lock()
_inflight = False
_done = threading.Event()
_done.set()
_executor: "concurrent.futures.ThreadPoolExecutor | None" = None


def _ttl_seconds() -> float:
    """读 TTL（逐次读 env，测试可 monkeypatch）；坏值回退默认并只告警一次。"""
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
    """后台按仓库最新元数据兜底刷新（Issue #6277），不运行在读路径上。

    GitCode 侧仓库改名后本地托管登记仍留旧名；这里按仓库当前名向 GitCode 拉取
    最新 name/full_name，命中改名时回写本地记录的展示字段。

    失败一律回退本地缓存旧值（fail-open）：单个仓库查询/回写失败不影响列表。
    """
    if not repos:
        return
    from src.kernel.repo_key import parse_repo_key
    from src.domains.runtime.public import VcsApiClient, list_vcs_platforms
    # 凭据探测留在 routes 层（凭据解析属路由职责）；懒导入避免模块环。
    from src.domains.mgmt.routes import repos as repos_mod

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
        # 本地不变量（Issue #6876）：repo_name 必须等于可访问 slug。历史行曾被写成
        # VCS 展示名，探活拿它拼 URL 恒 404 → 误删。这里就地修，不依赖远端响应。
        # 地址不变量只有一处实现：复用探活的 _repo_address（full_name 优先，其次
        # repo_key），owner 与 slug 必然同源，不会写出自相矛盾的行。
        _, _addr_owner, _slug = repos_mod._repo_address(r)
        if _slug and (str(r.get("repo_name") or "") != _slug
                      or str(r.get("repo_owner") or "") != _addr_owner):
            try:
                from src.domains.mgmt.user import db as _udb
                _ok = _udb.update_managed_repo_metadata(
                    repo_key, _addr_owner, _slug, f"{_addr_owner}/{_slug}")
            except Exception as e:
                _ok = False
                log.warning(f"managed metadata refresh: repair repo_name failed for {repo_key}: {e}")
            if _ok:
                r["repo_owner"] = _addr_owner
                r["repo_name"] = _slug
                log.info(f"managed metadata refresh: repaired repo_name -> slug for {repo_key}")
            elif _slug:
                log.warning(f"managed metadata refresh: repair not persisted for {repo_key}")
        if known_platforms and provider not in known_platforms:
            _mark_refreshed(repo_key, now)
            continue
        if provider not in token_cache:
            token_cache[provider] = repos_mod._probe_repo_token(username, user_id, provider)
        token = token_cache[provider]
        if not token:
            # 无 token 时同样写入刷新时间：否则该仓每次列表请求都重复探测 token。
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
        # The VCS display name is not a URL slug: a project renamed after it was
        # registered keeps a name that no longer matches its path, and every
        # /repos/{owner}/{repo} call built from it misses the repository.
        new_name = ""
        if not new_full:
            _mark_refreshed(repo_key, now)
            continue
        new_owner, _, new_repo = new_full.rpartition("/")
        new_name = new_repo
        if not new_owner or not new_repo:
            _mark_refreshed(repo_key, now)
            continue

        # 基准取存储行值：repo_key 不随改名更新，以它为基准会让短路条件恒不成立。
        current_full = str(r.get("full_name") or "").strip()
        stored_name = str(r.get("repo_name") or "")
        if new_full == current_full and new_name == stored_name:
            _mark_refreshed(repo_key, now)
            continue

        from src.domains.mgmt.user import db as user_db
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
    """后台执行一次元数据刷新；任何异常吞掉并记日志，不影响列表响应。"""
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
    """等待本轮后台刷新结束；当前无在飞刷新视为已结束。"""
    with _guard:
        event = _done
        if not _inflight:
            return True
    return event.wait(timeout)


def schedule(user: dict, repos: list[dict]) -> None:
    """列表请求只登记后台刷新后立即返回，不在读路径上访问上游。

    进程内单飞：已有刷新在队/在飞时直接跳过，常驻执行器的线程只在首次登记时创建。
    """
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
        # 快照与请求响应解耦：后台回写不会改动本次响应正在读取的行。
        executor.submit(_run, user, [dict(r) for r in repos])
    except Exception as e:
        log.warning(f"managed metadata refresh: schedule failed: {e}")
        with _guard:
            _inflight = False
            _done.set()
            if _executor is executor:
                _executor = None