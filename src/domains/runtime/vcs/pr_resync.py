"""PR head 分支删除重建后的元数据重解析（Issue #5204）。

问题：同名 head 分支被删除后按相同名称重建并推送新提交时，provider 侧的 MR
记录可能仍冻结在旧 head.sha（实测 head.sha=f9cc220 vs 远端 tip=92f0e9d），
`pulls get` / `pulls files` 会静默返回旧快照，只有 close→open 才重解析。

本模块提供与 provider 无关的纯函数与一个短窗 tip 缓存：

- ``push_branch`` / ``push_head_sha`` / ``push_is_deletion``：从 push payload
  中各平台方言提取被推送分支名与新 tip；
- ``push_requires_pr_resync``：push 到达时是否需要对关联 MR 重解析；
- ``head_sync_fields`` / ``apply_head_sync``：把权威远端 tip（push payload 的
  ``after`` 或分支查询结果）叠加回 MR 详情，并在失配时给出显式告警字段；
- ``note_push_event`` / ``push_tip`` / ``clear_push_tips``：push 事件到达即记录
  「分支 → 最新 tip」，供后续 ``pulls get/files`` 在 provider 缓存滞后时优先
  采用 push 的权威 tip（无需 close→open）；
- ``remember_branch_tip`` / ``cached_branch_tip`` / ``remember_pull_context`` /
  ``cached_pull_context``：读侧短窗缓存，避免每次 ``pulls get/files`` 都重复
  查询 provider branches/detail。

设计原则：只新增字段、不改既有字段语义；无法判定时 fail-open（不误标 stale）。

**部署形态说明（Issue #5204 QA）**：以上 tip/context 缓存均为**进程内**短窗缓存
（默认 300s，``GRAPE_PR_PUSH_TIP_TTL`` 可调），仅覆盖「push 投递/一次读 → 紧随
其后的读」这段窗口。多进程/多 worker 部署下 push 事件进程与读请求进程可能不同，
缓存不共享 → 这部分加速收益会丢失；此时自动重解析仍由 ``branches``/``commits``
远端查询兜底，功能正确性不依赖缓存，只是多一次 provider 调用。如需跨进程收益，
应替换为共享存储（Redis/DB）实现，本模块不内置。
"""
from __future__ import annotations

import os
import threading
import time

from src.kernel.config import log

# push payload 里表示删除的零 SHA（GitHub/GitCode/GitLab 均为 40 个 0）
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
    """读取缓存 TTL（惰性读取环境变量，非法值容错回退默认值）。

    Issue #5204 QA：避免导入期 ``float(os.environ...)`` 在非法配置时使 import
    崩溃、以及改配置必须重启；此处每次调用重新解析并容错。
    """
    raw = os.environ.get("GRAPE_PR_PUSH_TIP_TTL")
    if not raw:
        return _DEFAULT_TTL_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_TTL_SECONDS
    return value if value > 0 else _DEFAULT_TTL_SECONDS


_TIP_LOCK = threading.Lock()
_TIPS: dict[str, tuple[float, str]] = {}
_BRANCH_LOCK = threading.Lock()
_BRANCH_TIPS: dict[str, tuple[float, str]] = {}
_CONTEXT_LOCK = threading.Lock()
_CONTEXTS: dict[str, tuple[float, dict]] = {}


def _clean(value) -> str:
    return str(value or "").strip()


def _is_zero(sha: str) -> bool:
    sha = _clean(sha)
    return bool(sha) and set(sha) <= {"0"}


def push_branch(payload: dict) -> str:
    """提取 push 事件被推送的分支名（去掉 refs/heads/ 前缀）。"""
    if not isinstance(payload, dict):
        return ""
    raw = _clean(payload.get("branch"))
    if not raw:
        raw = _clean(payload.get("ref"))
        if raw.startswith("refs/heads/"):
            raw = raw[len("refs/heads/"):]
        elif raw.startswith("refs/"):
            # tag 等非分支 ref 不参与 MR head 重解析
            return ""
    return raw


def push_head_sha(payload: dict) -> str:
    """提取 push 事件的新 tip SHA。

    兼容：``after``（GitCode/GitHub/GitLab push）、``head``、``checkout_sha``、
    GitLab ``object_attributes.last_commit.id``。
    """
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
    """是否为纯删除 push（after 全 0 或显式 deleted 标记）。

    删除本身不触发重解析；同一分支「删除后重建」的再次 push 会带非零 after，
    由 ``push_requires_pr_resync`` 判定为需要重解析。
    """
    if not isinstance(payload, dict):
        return False
    if payload.get("deleted") is True:
        return True
    return _is_zero(push_head_sha(payload))


def push_requires_pr_resync(payload: dict, recorded_head_sha: str) -> bool:
    """push 到达时是否需要重解析关联 MR 元数据。

    覆盖：同名分支删除重建（新 tip ≠ 记录 sha）、首次推送（记录 sha 为空）、
    force-push（新 tip ≠ 记录 sha）。纯删除（after 全 0）返回 False，等待重建
    push 再处理；分支名/新 tip 缺失返回 False（无法判定，保持旧行为）。
    """
    if not push_branch(payload) or push_is_deletion(payload):
        return False
    after = push_head_sha(payload)
    if not after:
        return False
    recorded = _clean(recorded_head_sha)
    if not recorded:
        return True
    return recorded != after


def head_sync_fields(recorded_sha: str, remote_sha: str, head_ref: str = "",
                     branch_exists: bool = True) -> dict:
    """生成 MR head 失配的显式告警字段（向后兼容：只新增，不删既有）。

    - head 分支不存在：``head_stale_reason=head_branch_missing``；
    - 记录 sha 与远端 tip 不一致：``head_stale_reason=head_sha_mismatch``；
    - 一致或无法判定：``head_stale=False``（空 dict，调用方不附加）。
    """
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
        return {
            "head_stale": True,
            "head_stale_reason": "head_sha_mismatch",
            "head_branch": head_ref,
            "recorded_head_sha": recorded,
            "remote_head_sha": remote,
        }
    return {}


def apply_head_sync(detail: dict, remote_sha: str, head_ref: str = "",
                    branch_exists: bool = True) -> dict:
    """把权威远端 tip 叠加回 MR 详情，并附加 stale 告警字段。

    - 远端 tip 与记录的 ``head.sha`` 不一致：覆盖 ``head.sha`` 为远端 tip，
      附加 ``head_sha_refreshed=True`` / ``recorded_head_sha`` / ``stale``；
    - head 分支不存在：不覆盖 sha，附加 ``stale`` 告警（reason=head_branch_missing）；
    - 一致或无法判定：原样返回（不新增字段）。
    """
    if not isinstance(detail, dict):
        return detail
    head = detail.get("head")
    if not isinstance(head, dict):
        return detail
    head = dict(head)
    detail["head"] = head
    recorded = _clean(head.get("sha"))
    ref = _clean(head.get("ref")) or _clean(head_ref)
    fields = head_sync_fields(recorded, remote_sha, ref, branch_exists)
    if not fields:
        return detail
    stale = dict(fields)
    detail["stale"] = stale
    if fields.get("head_stale_reason") == "head_sha_mismatch":
        head["sha"] = _clean(remote_sha)
        detail["head_sha_refreshed"] = True
        detail["head_sha_source"] = "remote_branch_tip"
        detail["recorded_head_sha"] = recorded
    return detail


def _tip_key(repo_key: str, branch: str) -> str:
    return f"{_clean(repo_key)}|{_clean(branch)}"


def note_push_event(repo_key: str, payload: dict) -> dict:
    """push 事件到达时记录分支最新 tip（幂等，纯删除不记录）。

    返回 ``{"branch", "head_sha", "recorded": bool, "resync_required": bool|None}``。
    ``resync_required`` 复用 ``push_requires_pr_resync`` 单点判定（非删除 push 且
    带新 tip 即需要重解析）；无法判定时返回空字段，调用方按 fail-open 处理。
    """
    branch = push_branch(payload)
    sha = push_head_sha(payload)
    out = {"branch": branch, "head_sha": sha, "recorded": False,
           "resync_required": None}
    if not branch or not sha or push_is_deletion(payload):
        return out
    out["resync_required"] = push_requires_pr_resync(payload, "")
    now = time.monotonic()
    with _TIP_LOCK:
        _TIPS[_tip_key(repo_key, branch)] = (now + push_tip_ttl_seconds(), sha)
    # push 改变 tip → 丢弃该仓库的 PR 上下文读侧缓存，避免 files 复用旧上下文。
    _invalidate_pull_contexts(repo_key)
    out["recorded"] = True
    log.info(f"PR resync: push tip recorded repo={repo_key} branch={branch} "
             f"sha={sha[:12]}")
    return out


def push_tip(repo_key: str, branch: str) -> str:
    """读取未过期的 push tip；无记录/已过期返回空串。"""
    if not branch:
        return ""
    key = _tip_key(repo_key, branch)
    with _TIP_LOCK:
        entry = _TIPS.get(key)
        if not entry:
            return ""
        expires_at, sha = entry
        if time.monotonic() >= expires_at:
            _TIPS.pop(key, None)
            return ""
        return sha


def clear_push_tips() -> None:
    """清空 push tip 缓存（测试/运维用）。"""
    with _TIP_LOCK:
        _TIPS.clear()


# === 读侧短窗缓存：减少 pulls get/files 重复 provider 调用（Issue #5204 QA） ===

def remember_branch_tip(repo_key: str, branch: str, sha: str) -> None:
    """缓存远端分支 tip 查询结果，供紧随其后的读请求复用（进程内）。"""
    if not branch or not sha:
        return
    key = _tip_key(repo_key, branch)
    with _BRANCH_LOCK:
        _BRANCH_TIPS[key] = (time.monotonic() + push_tip_ttl_seconds(), _clean(sha))


def cached_branch_tip(repo_key: str, branch: str) -> str:
    """读取未过期的分支 tip 读侧缓存；无记录/已过期返回空串。"""
    if not branch:
        return ""
    key = _tip_key(repo_key, branch)
    with _BRANCH_LOCK:
        entry = _BRANCH_TIPS.get(key)
        if not entry:
            return ""
        expires_at, sha = entry
        if time.monotonic() >= expires_at:
            _BRANCH_TIPS.pop(key, None)
            return ""
        return sha


def clear_branch_tips() -> None:
    with _BRANCH_LOCK:
        _BRANCH_TIPS.clear()


def _context_key(repo_key: str, number) -> str:
    return f"{_clean(repo_key)}|#{_clean(number)}"


def remember_pull_context(repo_key: str, number, ctx: dict | None) -> None:
    """缓存 PR head 解析上下文，供紧随其后的 ``pulls files`` 复用（进程内）。"""
    if not isinstance(ctx, dict) or not ctx or ctx.get("unknown"):
        return
    with _CONTEXT_LOCK:
        _CONTEXTS[_context_key(repo_key, number)] = (
            time.monotonic() + push_tip_ttl_seconds(), dict(ctx))


def cached_pull_context(repo_key: str, number) -> dict | None:
    """读取未过期的 PR head 上下文缓存；无记录/已过期返回 None。"""
    key = _context_key(repo_key, number)
    with _CONTEXT_LOCK:
        entry = _CONTEXTS.get(key)
        if not entry:
            return None
        expires_at, ctx = entry
        if time.monotonic() >= expires_at:
            _CONTEXTS.pop(key, None)
            return None
        return dict(ctx)


def _invalidate_pull_contexts(repo_key: str) -> None:
    """丢弃某仓库的 PR 上下文缓存（push 改写 tip 后调用）。"""
    prefix = f"{_clean(repo_key)}|#"
    with _CONTEXT_LOCK:
        for key in [k for k in _CONTEXTS if k.startswith(prefix)]:
            _CONTEXTS.pop(key, None)


def clear_pull_contexts() -> None:
    with _CONTEXT_LOCK:
        _CONTEXTS.clear()