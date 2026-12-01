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
  采用 push 的权威 tip（无需 close→open）。

设计原则：只新增字段、不改既有字段语义；无法判定时 fail-open（不误标 stale）。
"""
from __future__ import annotations

import os
import threading
import time

from src.kernel.config import log

# push payload 里表示删除的零 SHA（GitHub/GitCode/GitLab 均为 40 个 0）
_ZERO_SHA = "0" * 40

# push tip 缓存短窗：覆写 provider 滞后快照只需覆盖「push 投递 → 下一次 reads」
# 这段窗口；默认 300s（与 webhook 租约同量级），可用环境变量调整。
PUSH_TIP_TTL_SECONDS = float(os.environ.get("GRAPE_PR_PUSH_TIP_TTL", "300"))

_TIP_LOCK = threading.Lock()
_TIPS: dict[str, tuple[float, str]] = {}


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

    返回 ``{"branch", "head_sha", "recorded": bool, "resync_required": None}``。
    无法判定时返回空字段，调用方按 fail-open 处理。
    """
    branch = push_branch(payload)
    sha = push_head_sha(payload)
    out = {"branch": branch, "head_sha": sha, "recorded": False}
    if not branch or not sha or push_is_deletion(payload):
        return out
    now = time.monotonic()
    with _TIP_LOCK:
        _TIPS[_tip_key(repo_key, branch)] = (now + PUSH_TIP_TTL_SECONDS, sha)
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