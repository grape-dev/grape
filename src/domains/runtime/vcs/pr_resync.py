from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict

from src.kernel.config import log

_ZERO_SHA = "0" * 40

# push tip / 读侧缓存短窗：覆写 provider 滞后快照只需覆盖「push 投递 → 下一次
# reads」这段窗口；默认 300s（与 webhook 租约同量级为设计推演口径），可用环境变量
# ``GRAPE_PR_PUSH_TIP_TTL`` 调整。
# Issue #5204 数值五源④ measured 定案（MR !3108 架构复审 F2/B2）：本地 push→tip 可见性
# 滞后 P95 实测 3ms（下界）+ VCS API 缓存秒级经验上界，300s 覆盖余量 >10×，维持 300。
# （evidence-v2/push_tip_ttl_measurement.md）
# 登记见 docs/issue-5204/pending-values.md。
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


# CS4-22（MR !3108 架构复审 Required）：三个 TTL 缓存原为「只增不减」的普通
# dict——长驻进程下逐键累积无上界。统一收敛到下面的有界 TTL 缓存：插入时顺带
# 清扫过期键，超过容量上限（默认 4096，``GRAPE_PR_CACHE_MAX_ENTRIES`` 可调）按
# LRU 淘汰最久未读的键。读路径未命中/过期返回空（fail-open 语义不变，功能正确
# 性不依赖缓存）。
# 值待定案：<undecided: 需要单进程常驻内存预算与缓存键基数峰值测量>（登记于
# docs/issue-5204/pending-values.md；与仓内既有 4096 档位一致（6045/6048
# pending-values 同值条目），暂作临时工作值）。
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
        # 插入时顺带清扫过期键（增量场景 O(n)，n≤上限 4096，写入频率低）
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


# ``head_sync_fields`` / ``apply_head_sync`` 的 ``tip_source`` 取值：
# ``"push"``（push 事件记录的权威 tip）、``"cache"``（读侧缓存快照，非实时远端读取）、
# ``"branch"``/``"branches"``/``"commits"``（实时 provider 读取）。除 ``"cache"`` 外的
# 取值都证明 sha 来自当前远端分支 tip；缓存快照可能整体落后分支，故标
# ``provider_snapshot_stale``，不覆盖记录值 head.sha。
SNAPSHOT_TIP_SOURCE = "cache"
HEAD_SHA_SOURCE_REMOTE_TIP = "remote_branch_tip"
HEAD_SHA_SOURCE_SNAPSHOT_STALE = "provider_snapshot_stale"
# 远端 tip 根本无法解析（详情不可取/查询异常）时既非实时 tip、也无缓存快照可标，
# 单列此态，避免把「取号失败」误标成「只取到缓存快照」（Issue #7255）。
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
        # 缓存快照与记录 head 不一致不能证明分支前移：快照自身可能就是滞后一侧。
        # 标为快照来源，调用方就不会把它当成当前分支 tip（Issue #7255）；只有实时/
        # push 读取才是权威。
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
        # 缓存快照与记录 head 相等也不能证明它就是远端 tip：两者可能一起落后分支。
        # 仍标 ``provider_snapshot_stale``，让调用方回源实时 tip 而不是把快照当权威
        # （Issue #7255 AC-1）。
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
    # 回源提示 + 未同步标记（Issue #7048 AC-1）：`not_resynced` 只在 sha **未**刷新时置真，
    # 成功回源仅以 `head_sha_refreshed` 表达，二者互斥——否则消费方无法区分「已回源」
    # 与「未回源」，会再做一次 ls-remote 抵消回源本身。
    if reason == "head_sha_mismatch":
        head["sha"] = _clean(remote_sha)
        detail["head_sha_refreshed"] = True
        detail["head_sha_source"] = HEAD_SHA_SOURCE_REMOTE_TIP
        detail["recorded_head_sha"] = recorded
        detail["resync_hint"] = (
            "head.sha 与远端分支 tip 不一致，已按远端 tip 重解析；"
            "如需 provider 侧 mergeable/commits 一并刷新，调用 pulls refresh。")
    elif reason == HEAD_SHA_SOURCE_SNAPSHOT_STALE:
        # 保留记录 head.sha：唯一可得的 tip 是缓存快照，并非已确认的远端读取。
        # 同时给出两个 sha 与来源，调用方据此判定它不是权威分支 tip。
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
    """无法解析远端 head tip 时的显式未同步标记（Issue #7048 AC-1）。

    与 ``apply_head_sync`` 的 branch_missing 分支同口径，供 tip 查询异常/详情不可取的
    调用点在跳过回源时使用；无标注即等于静默返回旧快照。
    """
    if not isinstance(detail, dict):
        return detail
    detail["not_resynced"] = True
    # Issue #7255：tip 取号失败时 head.sha 未被远端核验；但它既非实时 tip 也非缓存
    # 快照，不能标 ``provider_snapshot_stale``（该枚举专指读侧缓存快照）。单列
    # ``head_tip_unresolved``，让调用方如实区分「回源失败」与「只拿到缓存」。
    detail["head_sha_source"] = HEAD_SHA_SOURCE_TIP_UNRESOLVED
    detail["head_stale_reason"] = HEAD_SHA_SOURCE_TIP_UNRESOLVED
    head = detail.get("head")
    if isinstance(head, dict):
        detail["recorded_head_sha"] = _clean(head.get("sha"))
    # AC2 要求同时给出两个 sha；tip 不可解析时 remote 显式留空，不省略该字段。
    detail["remote_head_sha"] = ""
    detail["resync_hint"] = (
        "无法解析远端 head 分支 tip，head.sha 为快照值；请核对分支后重试，"
        "或调用 pulls refresh。")
    return detail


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
    # push 改变 tip → 丢弃该仓库的 PR 上下文读侧缓存，避免 files 复用旧上下文。
    _invalidate_pull_contexts(repo_key)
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


# === 读侧短窗缓存：减少 pulls get/files 重复 provider 调用（Issue #5204 QA） ===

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