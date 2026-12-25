from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict

from src.kernel.config import log
from src.domains.runtime.engine.a2a_sha_authority import DELIVERY_SHA_SOURCE_API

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
# PR 订阅 head 权威解析缓存（Issue #7397）：同一 PR 的 fan-out 事件共用一次
# `pulls.get` 结果。成功值窗口与读侧 tip 缓存同量级；降级值窗口更短，让恢复
# 后能尽快重新回读（否则一次抖动会把整窗派发压在滞后 head 上）。
_PR_HEAD_LOCK = threading.Lock()
_PR_HEADS = _BoundedTTLCache()
_DEFAULT_PR_HEAD_LIVE_TTL = 300.0
# 数值五源（架构守护 MR !4337 B2 Critical，登记：docs/issue-7397/pending-values.md）：
#   1. 取值来源：Issue #7397 PR head 权威解析缓存新增的降级档 TTL，非既有配置迁移
#   2. 上游约束：GitCode pulls.get 恢复后 head 应尽快重新回读（降级窗=陈旧 head 派发窗）
#   3. 影响面：降级值缓存窗口=值本身（15s 内恢复后的 PR 事件仍用滞后 head 派发）
#   4. 回退路径：env GRAPE_PR_RESYNC_DEGRADE_TTL 可覆盖（默认保留现值 15）
#   5. 定案证据：<undecided: 需要降级触发频率与恢复后 head 回读延迟 p50/p95 实测来收敛
#      （窗口过长把整窗派发压在滞后 head 上，过短放大 pulls.get 调用）>
_DEFAULT_PR_HEAD_DEGRADED_TTL = 15.0  # <undecided: pending-values>


# _env_positive_float 收敛（架构守护 MR !4337 第 2 轮 CS1-14）：与
# local_claimer 各持一份同构拷贝，收敛到 src/kernel/env_values.py 共享实现。
from src.kernel.env_values import env_positive_float as _env_positive_float


def pr_head_authority_ttl_seconds(live: bool) -> float:
    if live:
        return _env_positive_float("GRAPE_PR_HEAD_AUTHORITY_TTL",
                                   _DEFAULT_PR_HEAD_LIVE_TTL)
    if os.environ.get("GRAPE_PR_HEAD_AUTHORITY_DEGRADED_TTL"):
        return _env_positive_float("GRAPE_PR_HEAD_AUTHORITY_DEGRADED_TTL",
                                   _DEFAULT_PR_HEAD_DEGRADED_TTL)
    # 数值五源第 4 条回退路径（MR !4337 B2）：新档 env 覆盖，默认保留现值 15。
    if os.environ.get("GRAPE_PR_RESYNC_DEGRADE_TTL"):
        return _env_positive_float("GRAPE_PR_RESYNC_DEGRADE_TTL",
                                   _DEFAULT_PR_HEAD_DEGRADED_TTL)
    # 单配 live 档时按默认短窗比例缩放降级档，避免一次配置把「降级窗口更短」
    # 的语义抹平（Issue #7397 QA）。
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


def resolve_pr_subscription_head(repo_key: str, pr_number, recorded_sha: str = "",
                                 head_ref: str = "") -> dict:
    """PR 订阅事件 head 权威解析（Issue #7397）。

    事件 payload 的 head 在 squash 合并后会滞后于真实 tip，而派发/去重锚点与注入
    env 必须与审查实际检出的 head 同源。这里以现场 ``pulls.get`` 的 ``head.sha`` 为
    唯一权威：成功即以现场值覆盖（漂移标注复用 ``head_sync_fields``），失败 fail-open
    保留 payload 值并显式标注 ``payload:degraded:<reason>``，不阻断派发。
    成功/降级结果按 (repo, pr, recorded head) 短窗缓存：只有携带同一 payload head 的
    fan-out 事件才复用一次回读，新 head 的推送事件必然重新回读（否则会在窗口内把
    更新的 head 回退成缓存的旧现场值）。
    """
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
    # 缓存键纳入 recorded head：同一 payload head 的 fan-out 复用，新 payload head
    # 不能命中旧键，从而强制重新回读（Issue #7397 QA）。
    cache_key = f"{_context_key(repo_key, n)}|{recorded}"
    with _PR_HEAD_LOCK:
        cached = _PR_HEADS.get(cache_key)
    if not isinstance(cached, dict):
        try:
            from src.domains.runtime.engine.repogit import resolve_pr_head_from_api
            live = resolve_pr_head_from_api(repo_key, n) or {}
        except Exception as e:  # noqa: BLE001 - 现场回读失败按降级保留 payload 值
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
    # 漂移标注依赖本次 payload 的 recorded head——缓存只存现场解析结果，
    # 避免同一 PR 的下一条事件复用上一条事件的 recorded 值产生假漂移。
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
    # push 改变 tip → 丢弃该仓库的 PR 上下文读侧缓存，避免 files 复用旧上下文。
    _invalidate_pull_contexts(repo_key)
    # 同时丢弃现场 head 权威缓存：窗口内可能已有按旧 payload head 缓存的现场值，
    # 新 tip 落地后必须重新回读，不能把旧现场值套到更新的事件上（Issue #7397 QA）。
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