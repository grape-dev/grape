"""合入结果与 PR head 一致性（landed_sha 口径，Issue #7171）。

契约：PR 对象记录的 ``head.sha`` 是快照，不等于已合入内容；下游（审查/看板/
审计/门禁）必须以 ``landed_sha`` 核对，不能用 ``head.sha`` 推断落树。

本模块以纯函数提供发起快照与落树核对，供 api 合入路径与事件落库共用同一口径：

- **发起快照**：合入发起时以重读的源分支 tip 作落树基准，PR 对象记录的
  ``head.sha`` 只作对账输入；两者不一致显式记录 ``head_snapshot_stale``；
- **落树核对**：上游返回的实际合入 sha 与合入时刻 head 比对。sha 相同为
  ``matched``；提交图能判定 landed 包含 head（或两者提交树相同）为内容一致；
  提交图能判定 landed 落后于 head（head 有 landed 没有的提交）为 ``mismatch``；
  其余无法判定为 ``unverified``，绝不伪装一致。

阻断/告警模式由 ``GRAPE_MERGE_LANDED_SHA_MODE`` 控制（``alarm`` 默认，``block``
在发起快照失配或源分支 tip 不可解析时拒绝合入）。合入已在上游完成后无法回滚，
故 post-merge 只告警并显式回传真实 ``landed_sha``，不静默放行。
"""
from __future__ import annotations

import os

from src.kernel.sha_snapshot import same_commit

MODE_ENV = "GRAPE_MERGE_LANDED_SHA_MODE"
MODE_ALARM = "alarm"
MODE_BLOCK = "block"
_BLOCK_VALUES = ("block", "blocking", "enforce", "strict")

LANDED_SHA_FIELD = "landed_sha"
HEAD_AT_MERGE_FIELD = "head_sha_at_merge"
SOURCE_TIP_FIELD = "source_branch_tip_sha"
RECORDED_HEAD_FIELD = "recorded_head_sha"
HEAD_BRANCH_FIELD = "head_branch"
STATUS_FIELD = "landed_sha_status"
MISMATCH_FIELD = "landed_sha_mismatch"
REASON_FIELD = "landed_sha_reason"
LANDED_TREE_FIELD = "landed_tree_sha"
HEAD_TREE_FIELD = "head_tree_sha"
SOURCE_MISMATCH_FIELD = "source_snapshot_mismatch"
SOURCE_REASON_FIELD = "source_snapshot_reason"

# 提交图关系（相对 landed 与 head）：landed 包含 head / landed 是 head 的祖先。
RELATION_HEAD_IN_LANDED = "head_in_landed"
RELATION_LANDED_IN_HEAD = "landed_in_head"
RELATION_DIVERGED = "diverged"

STATUS_MATCHED = "matched"
STATUS_TREE_MATCHED = "tree_matched"
STATUS_MISMATCH = "mismatch"
STATUS_UNKNOWN = "unknown"
STATUS_UNVERIFIED = "unverified"

REASON_HEAD_SNAPSHOT_STALE = "head_snapshot_stale"
REASON_SOURCE_TIP_UNRESOLVED = "source_tip_unresolved"
REASON_LANDED_RESOLVED = "landed_sha_matches_head"
REASON_LANDED_TREE_RESOLVED = "landed_tree_matches_head"
REASON_LANDED_CONTAINS_HEAD = "landed_contains_head"
REASON_LANDED_DIFFERS = "landed_sha_differs_from_head"
REASON_LANDED_UNRESOLVED = "landed_sha_unresolved"
REASON_HEAD_UNRESOLVED = "head_sha_unresolved"
REASON_TREE_UNRESOLVED = "tree_unresolved"


def _clean(value) -> str:
    return str(value or "").strip()


def merge_landed_mode() -> str:
    """合入偏差处置模式：``block``（显式配置）或默认 ``alarm``。"""
    raw = _clean(os.environ.get(MODE_ENV)).lower()
    return MODE_BLOCK if raw in _BLOCK_VALUES else MODE_ALARM


def evaluate_source_snapshot(recorded_head_sha: str, source_tip_sha: str,
                             head_branch: str = "") -> dict:
    """合入发起快照判定：落树基准取发起时刻重读的源分支 tip。

    - tip 不可读：``basis`` 退回记录 head，``unknown=True``（显式 unresolved，
      不伪造通过，也不改基准）；
    - tip 与记录 head 一致：一致，无需事后再报；
    - 不一致：``mismatch=True``（``head_snapshot_stale``）。记录 head 可能停在
      重推前/更早的合入快照，此时**落树必须按 tip 生成**，其余按处置模式告警/阻断。
    """
    recorded = _clean(recorded_head_sha)
    tip = _clean(source_tip_sha)
    if not tip:
        return {
            "mismatch": False,
            "unknown": True,
            "basis": recorded,
            "reason": REASON_SOURCE_TIP_UNRESOLVED,
            RECORDED_HEAD_FIELD: recorded,
            SOURCE_TIP_FIELD: "",
            HEAD_BRANCH_FIELD: _clean(head_branch),
        }
    mismatch = bool(recorded) and not same_commit(recorded, tip)
    return {
        "mismatch": mismatch,
        "unknown": False,
        "basis": tip,
        "reason": REASON_HEAD_SNAPSHOT_STALE if mismatch else "",
        RECORDED_HEAD_FIELD: recorded,
        SOURCE_TIP_FIELD: tip,
        HEAD_BRANCH_FIELD: _clean(head_branch),
    }


def _landed_skeleton(landed: str, head: str) -> dict:
    """落树核对结果的共同骨架：默认 unresolved，不预置任何「一致」。"""
    return {
        STATUS_FIELD: STATUS_UNKNOWN,
        MISMATCH_FIELD: False,
        REASON_FIELD: "",
        LANDED_SHA_FIELD: landed,
        HEAD_AT_MERGE_FIELD: head,
    }


def _resolve_identity(out: dict, landed: str, head: str) -> bool:
    """填充 sha 缺失/相同两种终态；返回 True 表示已可返回，否则需继续比对。"""
    if not landed:
        out[REASON_FIELD] = REASON_LANDED_UNRESOLVED
        return True
    if not head:
        out[REASON_FIELD] = REASON_HEAD_UNRESOLVED
        return True
    if same_commit(landed, head):
        out[STATUS_FIELD] = STATUS_MATCHED
        out[REASON_FIELD] = REASON_LANDED_RESOLVED
        return True
    return False


def evaluate_landed(landed_sha: str, head_sha: str, landed_tree_sha: str = "",
                    head_tree_sha: str = "", relation: str = "") -> dict:
    """落树核对：上游实际合入 sha 是否与合入时刻 head 对应。

    返回 ``{status, mismatch, reason, landed_sha, head_sha, landed_tree_sha,
    head_tree_sha}``。``relation`` 描述 landed/head 的提交图关系：
    ``head_in_landed`` 表示 head 是 landed 的祖先（landed 含 head 的改动），
    ``landed_in_head`` 表示 landed 是 head 的祖先（落树是更旧快照），
    ``diverged``/空表示提交图无法定论。

    提交树只作**正向**证据：树相同即内容等价；树不同不构成 ``mismatch``——merge/
    squash/rebase 的落树提交建立在已推进的 base 上，tree 天然含 base 改动，
    与 head 树不同属常态。``landed_in_head`` 才是可判定的「更旧快照」。
    """
    landed = _clean(landed_sha)
    head = _clean(head_sha)
    landed_tree = _clean(landed_tree_sha)
    head_tree = _clean(head_tree_sha)
    relation = _clean(relation).lower()
    out = _landed_skeleton(landed, head)
    out[LANDED_TREE_FIELD] = landed_tree
    out[HEAD_TREE_FIELD] = head_tree
    if _resolve_identity(out, landed, head):
        return out
    if relation == RELATION_HEAD_IN_LANDED:
        out[STATUS_FIELD] = STATUS_TREE_MATCHED
        out[REASON_FIELD] = REASON_LANDED_CONTAINS_HEAD
        return out
    if relation == RELATION_LANDED_IN_HEAD:
        out[STATUS_FIELD] = STATUS_MISMATCH
        out[MISMATCH_FIELD] = True
        out[REASON_FIELD] = REASON_LANDED_DIFFERS
        return out
    if landed_tree and head_tree and landed_tree == head_tree:
        out[STATUS_FIELD] = STATUS_TREE_MATCHED
        out[REASON_FIELD] = REASON_LANDED_TREE_RESOLVED
        return out
    out[STATUS_FIELD] = STATUS_UNVERIFIED
    out[REASON_FIELD] = REASON_TREE_UNRESOLVED
    return out


def source_snapshot_fields(evaluation: dict) -> dict:
    """发起快照判定 → 可写入响应/合入日志的字段。"""
    ev = evaluation if isinstance(evaluation, dict) else {}
    return {
        RECORDED_HEAD_FIELD: ev.get(RECORDED_HEAD_FIELD, ""),
        SOURCE_TIP_FIELD: ev.get(SOURCE_TIP_FIELD, ""),
        HEAD_BRANCH_FIELD: ev.get(HEAD_BRANCH_FIELD, ""),
        SOURCE_MISMATCH_FIELD: bool(ev.get("mismatch")),
        SOURCE_REASON_FIELD: ev.get("reason", ""),
    }


def _payload_objects(payload: dict) -> "tuple[dict, dict]":
    """事件载荷里的 PR 对象与 object_attributes（缺失/异形归一为空 dict）。"""
    payload = payload if isinstance(payload, dict) else {}
    pr_obj = payload.get("pull_request") or payload.get("merge_request") or {}
    if not isinstance(pr_obj, dict):
        pr_obj = {}
    oa = payload.get("object_attributes")
    if not isinstance(oa, dict):
        oa = {}
    return pr_obj, oa


def _sha_of(raw) -> str:
    """sha 字段可能是字符串，也可能是 ``{"sha"/"id": ...}`` 对象。"""
    if isinstance(raw, dict):
        raw = raw.get("sha") or raw.get("id") or raw.get("commit_id")
    return _clean(raw)


_MERGE_COMMIT_KEYS = ("merge_commit_sha", "merge_commit", "merge_sha", "merged_sha")
_SQUASH_COMMIT_KEYS = ("squash_commit_sha",)


def _payload_head_sha(payload: dict) -> str:
    """PR 载荷中的合入时刻 head sha。"""
    pr_obj, oa = _payload_objects(payload)
    head = pr_obj.get("head") if isinstance(pr_obj.get("head"), dict) else {}
    last_commit = oa.get("last_commit") if isinstance(oa.get("last_commit"), dict) else {}
    return _clean(head.get("sha") or pr_obj.get("sha")
                  or last_commit.get("id") or last_commit.get("sha")
                  or oa.get("sha") or "")


def _payload_landed_sha(payload: dict) -> str:
    """PR 载荷中 provider 显式声明的落树提交 sha（merge/squash commit）。

    ``object_attributes.sha`` 在合入事件里是 head 提交，与 head 同值会假 ``matched``，
    不作落树来源；字段缺失返回空串，由调用方按 unresolved 处理。
    """
    pr_obj, oa = _payload_objects(payload)
    payload = payload if isinstance(payload, dict) else {}
    for source in (oa, pr_obj, payload):
        for key in _MERGE_COMMIT_KEYS + _SQUASH_COMMIT_KEYS:
            sha = _sha_of(source.get(key))
            if sha:
                return sha
    return ""


def _payload_merge_method(payload: dict) -> str:
    pr_obj, oa = _payload_objects(payload)
    payload = payload if isinstance(payload, dict) else {}
    state = pr_obj.get("mergeable_state") if isinstance(pr_obj.get("mergeable_state"), dict) else {}
    switch = state.get("merge_request_switch") if isinstance(state.get("merge_request_switch"), dict) else {}
    return _clean(oa.get("merge_method") or payload.get("merge_method")
                  or pr_obj.get("merge_method") or switch.get("merge_method")).lower()


def event_landed_fields(payload: dict) -> dict:
    """``pull_request_merged`` 事件载荷 → landed_sha 对账字段（纯函数，无网络）。

    事件侧不读取提交树（此处不发 API 调用），因此只在平台声明 ``ff`` 时据 sha
    差异判定 ``mismatch``；其余合入方式的 sha 天然不同，显式标 ``unverified`` 并把
    ``landed_sha`` 与 ``head_sha_at_merge`` 一并交出，由调用方继续核对。
    """
    payload = payload if isinstance(payload, dict) else {}
    landed = _payload_landed_sha(payload)
    head = _payload_head_sha(payload)
    method = _payload_merge_method(payload)
    out = _landed_skeleton(landed, head)
    if _resolve_identity(out, landed, head):
        return out
    if method in ("ff", "fast_forward", "fast-forward"):
        out[STATUS_FIELD] = STATUS_MISMATCH
        out[MISMATCH_FIELD] = True
        out[REASON_FIELD] = REASON_LANDED_DIFFERS
        return out
    out[STATUS_FIELD] = STATUS_UNVERIFIED
    out[REASON_FIELD] = REASON_TREE_UNRESOLVED
    return out
