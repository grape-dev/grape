"""事件类型分组单源常量（Issue #4965 / #5325 QA）。

评论族与自循环拦截集合统一取自 ``kernel.self_loop_guard``，本模块不再重复定义，
避免两处同名集合成员漂移。台账/受控清除覆盖的事件族显式另命名，
不与「自循环拦截集合」混用同名常量。
"""

from src.kernel.self_loop_guard import (
    COMMENT_EVENT_TYPES,
    SELF_LOOP_EVENT_TYPES,
)

# bot 可代发、需进台账/受控清除的 issue 事件族（建单/编辑/关闭/重开/指派/标签）
OUTBOUND_ISSUE_EVENT_TYPES = (
    "issue_opened", "issue_updated", "issue_closed",
    "issue_reopened", "issue_assigned", "issue_labeled",
)

# 台账命中 / 受控清除可见的事件族 = 自循环拦截集合 ∪ 可代发 issue 事件族。
# 仅用于「台账坐标提取 / 是否已被拦截」的读写侧，不用于自循环拦截决策。
LEDGER_EVENT_TYPES = SELF_LOOP_EVENT_TYPES | frozenset(OUTBOUND_ISSUE_EVENT_TYPES)

__all__ = [
    "COMMENT_EVENT_TYPES",
    "SELF_LOOP_EVENT_TYPES",
    "OUTBOUND_ISSUE_EVENT_TYPES",
    "LEDGER_EVENT_TYPES",
]
