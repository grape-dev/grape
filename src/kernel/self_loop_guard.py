"""自循环守卫的事件类型集合（单一事实源）。

同一条「bot / 本仓主机账号的自家动作被回投」拦截有三处入口：

- 路径 A：`run_pipeline` 里 actor 命中 bot 名单（不依赖配置级别）；
- 路径 B：`UserTokenHandler.is_self_loop_actor`（用户 token 仓，actor 与用户同源）；
- 路径 B fallback：`event_pipeline._is_path_b_self_loop`（handler 调用失败时兜底）。

三处此前各写一份事件类型名单，扩一处就会漏另外两处（状态变更族的回声正是这样漏掉的）。
集合集中在这里，三处共用。

``issue_opened`` 刻意不在集合内：bot 建单仍要走场景推荐，入口语义补判把
``status_changed`` 提级成 ``issue_opened`` 后同样走这条放行路径。
"""
from __future__ import annotations

# 评论族（评论 / Note），供 event_scope 等复用，避免各自维护一份同名集合。
COMMENT_EVENT_TYPES: frozenset[str] = frozenset({
    "issue_comment",
    "note_hook_pr",
})

# 评论族 + 状态变更族。状态变更不需要「开发者指令 / 澄清恢复」语义，跳过安全。
SELF_LOOP_EVENT_TYPES: frozenset[str] = COMMENT_EVENT_TYPES | frozenset({
    "issue_updated",
    "issue_closed",
})
