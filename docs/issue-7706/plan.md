# Issue #7706 — 方案设计

## 根因
两处事件遍历方向与 `get_events` 契约（`ORDER BY seq DESC`，最新在前）相反：
1. `issue_resume_core` 用 `reversed(get_events(...))` 找 `_last_completed_agent`，取到最早 completed 节点，`node.next` 算出错误 `resume_stage`。
2. `_resolve_continuation_target` 在 `owner_agent` 为哨兵（含 `resume`）时同样 `reversed` 扫描事件兜底，取到最早事件 `issue_opened` 的 `vod`。

## 改动
- 两处改为按 `seq` 倒序排序后扫描（兼容返回顺序差异），取最近节点。
- `_resolve_continuation_target` 对 `owner_agent=resume`：最近真实事件仍在途/失败时以该节点为当前被打断节点；否则回退到记录的非哨兵 `stage`，再默认 `issue`。
- 正常 `owner_agent` 非哨兵路径保持原判定；`owner_agent` 缺失时按事件倒序兜底、再 `stage`/`issue`。

## 测试
`tests/runtime/test_issue_7706_clarify_resume_target.py`：
- `stage=issue / owner_agent=resume` + 事件倒序（coding failed 最新）→ coding；
- resume 但最近事件 completed → 采用 stage；
- resume 无事件 → 采用 stage；
- 正常 `owner_agent=issue`、缺失 owner、缺失 owner+stage → 不误派。
- `issue_resume_core` 按最近完成节点 issue 推算 next=coding，并派发 coding。