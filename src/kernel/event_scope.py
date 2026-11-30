"""事件类型分组单源常量（Issue #4965）。

评论族与自循环护栏覆盖的事件类型在此集中定义，避免 event_pipeline 的
``_COMMENT_EVENT_TYPES`` 与 events 路由的 ``_SELF_LOOP_EVENT_TYPES`` 各写一份。
纯常量、无依赖，供 pipeline / routes 双向安全引用。
"""

COMMENT_EVENT_TYPES = ("issue_comment", "note_hook_pr")

ISSUE_EVENT_TYPES = (
    "issue_opened", "issue_updated", "issue_closed",
    "issue_reopened", "issue_assigned", "issue_labeled",
)

SELF_LOOP_EVENT_TYPES = COMMENT_EVENT_TYPES + ISSUE_EVENT_TYPES