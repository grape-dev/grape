"""webhook 归一化 canonical 出口（Issue #5302 D1/D2）。

归一化只产出**一份** canonical 结构，守卫不再各分支自猜载荷形态：
- ``canonical_event`` / ``canonical_action`` / ``canonical_content_key`` /
  ``canonical_body`` / ``canonical_object_family``（+ 既有 actor/repository）。

平台差异用平台卡声明位表达（动作词表必须落卡，不得落 webhook_dialect 族）：
``webhook_action_map`` / ``webhook_body_paths`` / ``webhook_content_key_paths`` /
``webhook_object_family_paths`` / ``webhook_redact_keys``。

本模块只做字段读取与 canonical 化，不改变既有分类判定语义（批次 1）。
"""
from __future__ import annotations

from src.domains.runtime.vcs.card_defaults import (
    DEFAULT_BODY_PATHS,
    DEFAULT_CONTENT_KEY_PATHS,
    DEFAULT_OBJECT_FAMILY_PATHS,
)
from src.domains.runtime.vcs.event_types import (
    ALL_ISSUE_EVENTS,
    ALL_PR_EVENTS,
    ISSUE_ASSIGNED,
    ISSUE_CLOSED,
    ISSUE_COMMENT,
    ISSUE_LABELED,
    ISSUE_OPENED,
    ISSUE_REOPENED,
    ISSUE_UPDATED,
    PR_CLOSED,
    PR_COMMENT,
    PR_MERGED,
    PR_OPENED,
    PR_REVIEW,
    PR_UPDATED,
)

# canonical 事件类型 → canonical 动作（守卫/规则读这一份，不再按平台猜动词）
_ACTION_BY_EVENT = {
    ISSUE_OPENED: "open",
    ISSUE_UPDATED: "update",
    ISSUE_CLOSED: "close",
    ISSUE_REOPENED: "reopen",
    ISSUE_ASSIGNED: "update",
    ISSUE_LABELED: "update",
    PR_OPENED: "open",
    PR_UPDATED: "update",
    PR_CLOSED: "close",
    PR_MERGED: "merge",
    PR_REVIEW: "review",
    PR_COMMENT: "comment",
    ISSUE_COMMENT: "comment",
}

# 同一 event_type 下仍需保留原动词的动作。
# 规则表按 (event_type, action) 匹配，而 PR_OPENED 同时承载 open 与 reopen：
# GitCode/GitLab 把 ``action=reopen`` 归一成 pull_request_opened，若再把动作折叠成
# ``open``，reopen 就会命中 ``(pull_request_opened, open)=allow`` 而绕过
# ``(pull_request_opened, reopen)=0`` 的拒绝项 —— 批次 1 承诺「不改判定语义」，
# 因此这里对 reopen 保留原动词（GitHub 发的是 ``reopened``，不在保留集内，
# 仍走 open，保持基线允许行为）。
#
# PR_UPDATED / PR_REVIEW 同理（架构守护 PR #2854 B-1 复核）：
# - GitHub ``edited`` 折叠成 ``update`` 后会落进 ``no_commit_on_pr_update`` 门
#   （``pr_update_triggers_subscription``）→ 基线（no_rule 放行）变 skip；
# - GitHub ``pull_request_review`` 发 ``submitted/edited/dismissed``，折叠成
#   ``review`` 后命中默认规则 ``(pull_request_review, review)=0`` → 基线放行变 skip；
#   GitCode 的 ``review``/``approve`` 不走保留集，仍按规则表拒绝。
# 两者都是基线「无规则命中 → 放行」的行为，保留原动词即保持基线判定不变
# （判定语义是否收紧应作为独立改动，经 shadow compare 后交维护者拍板）。
# 真推新提交（``synchronize``）不在此列——它折叠成 ``update`` 是想要的 canonical
# 语义，由 ``pr_update_triggers_subscription`` 读 before/after 放回主路由。
_PRESERVE_RAW_ACTIONS = {
    PR_OPENED: ("reopen",),
    PR_UPDATED: ("edited",),
    PR_REVIEW: ("submitted", "created", "dismissed", "edited"),
}

# 事件族键别名（卡片动作词表可按 issue / pull_request 嵌套声明）
_ISSUE_FAMILY_KEYS = ("issue", "issues", "issue_comment", "note")
_PR_FAMILY_KEYS = ("pull_request", "pull_request_comment", "merge_request",
                   "note", "pull_request_review", "pull_request_review_comment")

# 默认值只有一份（card_defaults）：平台卡 Builder 与 canonical 出口共用，避免漂移。
_DEFAULT_BODY_PATHS = DEFAULT_BODY_PATHS
_DEFAULT_CONTENT_KEY_PATHS = DEFAULT_CONTENT_KEY_PATHS
_DEFAULT_OBJECT_FAMILY_PATHS = DEFAULT_OBJECT_FAMILY_PATHS


def lookup_path(payload: dict, path: str):
    """按点分路径取值（只走 dict；缺失/空值返回 None）。"""
    cur = payload
    for seg in str(path or "").split("."):
        if not isinstance(cur, dict) or seg not in cur:
            return None
        cur = cur.get(seg)
    return cur


def first_path(payload: dict, paths) -> str:
    """按声明顺序取首个非空值并字符串化。"""
    for path in paths or ():
        value = lookup_path(payload, path)
        if value is None:
            continue
        text = str(value)
        if text:
            return text
    return ""


def _family_key(action_map: dict, family: str) -> dict:
    keys = _PR_FAMILY_KEYS if family == "pull_request" else _ISSUE_FAMILY_KEYS
    for key in keys:
        sub = action_map.get(key)
        if isinstance(sub, dict):
            return sub
    return {}


def _event_family(event_type: str) -> str:
    if event_type in ALL_PR_EVENTS:
        return "pull_request"
    if event_type in ALL_ISSUE_EVENTS:
        return "issue"
    return ""


# canonical_object_family 的单一枚举：PR 族对外只写 "pr"（消费方 `resolve_issue_id`
# 等只按 "pr" 判定）。动作词表族键仍用 _event_family 的 "pull_request"，两者不混用。
_OBJECT_FAMILY_NAMES = {"pull_request": "pr", "issue": "issue"}


def _object_family_name(family: str) -> str:
    return _OBJECT_FAMILY_NAMES.get(family, family)


def _resolve_object_family(payload: dict, specs) -> str:
    """对象族判定：命中声明路径（存在/值相等）→ pr；未命中 → 空串。

    空串由调用方按事件类型兜底（PR 事件→pr / Issue 事件→issue），避免声明位
    对未覆盖的载荷形态误判成 issue。
    """
    for spec in specs or ():
        if isinstance(spec, dict):
            path = spec.get("path", "")
            expected = spec.get("equals")
            value = lookup_path(payload, path)
            if expected is None:
                if value:
                    return "pr"
            elif value is not None and str(value) == str(expected):
                return "pr"
        else:
            if lookup_path(payload, spec):
                return "pr"
    return ""


def _card_declarations(card):
    if card is None:
        return {
            "webhook_action_map": {},
            "webhook_body_paths": _DEFAULT_BODY_PATHS,
            "webhook_content_key_paths": _DEFAULT_CONTENT_KEY_PATHS,
            "webhook_object_family_paths": _DEFAULT_OBJECT_FAMILY_PATHS,
        }
    return {
        "webhook_action_map": getattr(card, "webhook_action_map", {}) or {},
        "webhook_body_paths": getattr(card, "webhook_body_paths", ()) or _DEFAULT_BODY_PATHS,
        "webhook_content_key_paths": getattr(card, "webhook_content_key_paths", ()) or _DEFAULT_CONTENT_KEY_PATHS,
        "webhook_object_family_paths": getattr(card, "webhook_object_family_paths", ()) or _DEFAULT_OBJECT_FAMILY_PATHS,
    }


def _apply_action_map(event_type: str, raw_action: str, action_map: dict) -> str:
    """动作词表翻译（只补方言兜底，不覆盖既有精确分类，避免 merge/closed 回退）。

    支持 flat ``{verb: event_type}`` 与按事件族嵌套 ``{family: {verb: event_type}}``。
    """
    if not action_map or not raw_action:
        return event_type
    family = _event_family(event_type)
    sub = _family_key(action_map, family) if family else {}
    mapped = sub.get(raw_action) if sub else None
    if mapped is None:
        mapped = action_map.get(raw_action)
        if isinstance(mapped, dict):
            mapped = None
    if not mapped or mapped == event_type:
        return event_type
    # 只在方言落到通用兜底时翻译；精确分类（如 closed+merged→merged）不被覆盖。
    if event_type in (ISSUE_UPDATED, PR_UPDATED):
        return mapped
    return event_type


def build_canonical(provider: str, evt: dict, raw_action: str = "",
                    card=None) -> dict:
    """就地补齐 canonical 字段并返回 evt。

    canonical 字段同时写入 ``evt`` 顶层与 ``evt['payload']['_canonical_*']``：
    - 顶层供归一化验收/审计；
    - payload 内供守卫沿用既有 ``payload`` 入参直接读取。
    """
    if not isinstance(evt, dict):
        return evt
    payload = evt.get("payload")
    if not isinstance(payload, dict):
        payload = {}
        evt["payload"] = payload
    if card is None:
        try:
            from src.domains.runtime.vcs.platform_card import get_platform_card
            card = get_platform_card(provider)
        except (ImportError, AttributeError) as e:
            # 代码不一致（模块/符号缺失）——与「该平台没建卡」不是一类
            from src.kernel.config import log
            log.warning(f"canonicalize_event: platform card code mismatch for "
                        f"provider={provider!r} ({type(e).__name__}: {e!r}); "
                        f"continuing with empty declarations")
            card = None
        except Exception as e:
            # 预期面：未登记/未建卡的 provider（按空声明继续归一化）
            from src.kernel.config import log
            log.warning(f"canonicalize_event: no usable platform card for "
                        f"provider={provider!r} ({type(e).__name__}: {e!r}); "
                        f"continuing with empty declarations")
            card = None
    decl = _card_declarations(card)

    raw_action = str(raw_action or payload.get("_raw_action") or "").lower()
    event_type = str(evt.get("type") or "")
    event_type = _apply_action_map(event_type, raw_action, decl["webhook_action_map"])

    object_family = _resolve_object_family(payload, decl["webhook_object_family_paths"])
    # 评论族对象归属改读声明位（GitHub issue.pull_request / GitLab noteable_type）。
    if event_type == ISSUE_COMMENT and object_family == "pr":
        event_type = PR_COMMENT
    if not object_family:
        object_family = _object_family_name(_event_family(event_type))

    canonical_body = first_path(payload, decl["webhook_body_paths"])
    canonical_content_key = first_path(payload, decl["webhook_content_key_paths"])
    canonical_action = _ACTION_BY_EVENT.get(event_type, raw_action)
    if raw_action in _PRESERVE_RAW_ACTIONS.get(event_type, ()):
        # 规则表按 (event_type, action) 匹配：可区分动作不得被折叠（见上表注释）
        canonical_action = raw_action

    evt["type"] = event_type
    evt["canonical_event"] = event_type
    evt["canonical_action"] = canonical_action
    evt["canonical_content_key"] = canonical_content_key
    evt["canonical_body"] = canonical_body
    evt["canonical_object_family"] = object_family
    evt["canonical_actor"] = str(evt.get("actor") or "")
    evt["canonical_repo"] = str(evt.get("repository") or "")

    payload["_raw_action"] = raw_action
    payload["_canonical_event"] = event_type
    payload["_canonical_action"] = canonical_action
    payload["_canonical_content_key"] = canonical_content_key
    payload["_canonical_body"] = canonical_body
    payload["_canonical_object_family"] = object_family
    return evt
