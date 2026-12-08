"""仓库改名（旧名→新名）映射缓存——以仓库 id 为主键（Issue #5407）。

背景：仓库在 GitHub/GitCode 侧改名后，平台内以 `owner/repo` 为索引的链路（注入的
`REPO_FULL_NAME`/`REPO_OWNER`/`REPO_NAME`、上游写请求、git 凭据查找）全部停留旧名。
上游 3xx 重定向能纠正单个请求，但**每次请求都靠重定向**既慢又脆弱，且任务注入拿不到
新名；故把「改名事实」落成进程内缓存：上游跟随成功后写入，改名 webhook 到达时主动写入，
后续任务/请求直接按旧名查新名。

主键选择**仓库 id**：改名后 id 稳定不变（`github` 的 `/repositories/{id}` 落点即用它），
而 `owner/repo` 正是会变的那部分。两条索引并存：

- `(provider, old_full_name) -> new_full_name`：旧名直接查新名（高频路径）；
- `(provider, repo_id) -> new_full_name`：只拿到 id 的上游落点查新名（回查一次即可复用）。

零持久化：不新增 DB 列（避免跨副本一致性与迁移成本），TTL 到期后由下一次上游重定向或
改名 webhook 重新填充。kernel 层只依赖同层 `repo_key`，不 import domains（check-arch R1）。
"""
from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict

from src.kernel.config import log

# 缓存有效期：默认 24h（改名是低频事件，长 TTL 省上游回查；进程内重启即失效也无妨，
# 下一次重定向/改名 webhook 会重新填充）。
_RENAME_TTL_SECONDS = float(os.environ.get("GRAPE_REPO_RENAME_TTL_SECONDS", "86400") or 86400)
# 容量上限（防改名事件异常刷屏把进程内存打满）：超出按最旧淘汰。
_RENAME_CACHE_MAX = int(os.environ.get("GRAPE_REPO_RENAME_CACHE_MAX", "2000") or 2000)

_LOCK = threading.Lock()
# (provider, old_full_lower) -> (new_full_name, repo_id, ts)
_BY_NAME: "OrderedDict[tuple[str, str], tuple[str, str, float]]" = OrderedDict()
# (provider, repo_id) -> (new_full_name, ts)
_BY_ID: "OrderedDict[tuple[str, str], tuple[str, float]]" = OrderedDict()


def _norm_provider(provider: str) -> str:
    return str(provider or "").strip().lower()


def _split_full_name(name: str) -> tuple[str, str]:
    """`github:owner/repo` / `owner/repo` → (provider, owner/repo)；无法拆 → ("", "")。"""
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
    """过期淘汰 + 容量上限淘汰（调用方持锁）。"""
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
    """记录一次改名事实（旧名 → 新名，以仓库 id 为主键）。

    返回 True=写入/更新成功；False=参数不足或旧名与新名相同（无可记录事实）。
    """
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
    """旧名 → 新名；未知/未改名返回空串。

    返回空串而不是原名，是让调用方能区分「确有改名映射」与「没有信息」——
    避免把旧名当新名回写，也避免无映射时误触发 REPO_* 改写。
    """
    prov = _norm_provider(provider)
    full = str(full_name or "").strip()
    if not prov or not full:
        # 允许把 `github:old/repo` 这种带前缀的整键传进来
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
    """仓库 id → 新名；未知返回空串。"""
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
    """`github:old/repo` → `github:new/repo`；无映射（或伪仓库）返回空串。

    `new_full_name` 显式给定时直接按它改写（调用方已从上游落点拿到新名）。
    """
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
    """测试 seam：清空缓存（进程内改名事实可重建，不涉及持久化）。"""
    with _LOCK:
        _BY_NAME.clear()
        _BY_ID.clear()