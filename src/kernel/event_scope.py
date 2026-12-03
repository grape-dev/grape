"""事件类型分组单源常量（Issue #4965）。

评论族与自循环护栏覆盖的事件类型在此集中定义，避免 event_pipeline 的
``_COMMENT_EVENT_TYPES`` 与 events 路由的 ``_SELF_LOOP_EVENT_TYPES`` 各写一份。
纯常量、无依赖，供 pipeline / routes 双向安全引用。

Issue #5365：评论回执链的 parent/loop 元数据键与阈值也收在此处，
避免 pipeline / routes 各写一份环路字段名。
"""
import os

COMMENT_EVENT_TYPES = ("issue_comment", "note_hook_pr")

ISSUE_EVENT_TYPES = (
    "issue_opened", "issue_updated", "issue_closed",
    "issue_reopened", "issue_assigned", "issue_labeled",
)

SELF_LOOP_EVENT_TYPES = COMMENT_EVENT_TYPES + ISSUE_EVENT_TYPES

# Issue #5365：评论事件的 parent/loop 上下文元数据键（挂在 event payload 上）。
PARENT_COMMENT_ID_KEY = "parent_comment_id"
LOOP_DEPTH_KEY = "loop_depth"
# 同一回执链的默认允许深度；超过即视为自激环路终止派发（可经 env 覆盖）。
MAX_COMMENT_LOOP_DEPTH = 3


def _max_comment_loop_depth() -> int:
    """环路深度阈值（env ``COMMENT_LOOP_MAX_DEPTH`` 可覆盖，非法/非正回落默认）。"""
    raw = str(os.environ.get("COMMENT_LOOP_MAX_DEPTH") or "").strip()
    if not raw:
        return MAX_COMMENT_LOOP_DEPTH
    try:
        val = int(raw)
    except ValueError:
        return MAX_COMMENT_LOOP_DEPTH
    return val if val > 0 else MAX_COMMENT_LOOP_DEPTH


def _as_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def comment_loop_metadata(payload) -> dict:
    """从评论事件 payload 提取 ``{parent_comment_id, loop_depth}``。

    无 parent/loop 信息返回空 dict（真人评论/普通评论不受影响）。兼容
    payload 顶层键与 object_attributes 两种来源。
    """
    if not isinstance(payload, dict):
        return {}
    _oa = payload.get("object_attributes")
    _oa = _oa if isinstance(_oa, dict) else {}
    parent = payload.get(PARENT_COMMENT_ID_KEY) or _oa.get(PARENT_COMMENT_ID_KEY)
    depth = payload.get(LOOP_DEPTH_KEY)
    if depth is None:
        depth = _oa.get(LOOP_DEPTH_KEY)
    meta = {}
    if parent:
        meta[PARENT_COMMENT_ID_KEY] = str(parent)
    if depth is not None:
        meta[LOOP_DEPTH_KEY] = _as_int(depth)
    return meta


def is_comment_loop_exceeded(loop_depth) -> bool:
    """环路深度是否已达终止阈值（未知/非正深度视为未超限）。"""
    return _as_int(loop_depth) >= _max_comment_loop_depth()
