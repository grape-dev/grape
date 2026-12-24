# Plan：Issue #6860 — failed 终态评论分型与自动恢复

## 决策
| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 分型数据源 | 新增字段 / 读 `events.failure_info` | 后者 | 已有 `error_type`/`phase`/`root_cause`/`error_class`，不引入第二套口径 |
| 可重试判据 | 仅 root_cause / root_cause + 结构化正向证据 | 后者 | `engine` 是默认桶，业务侧失败也会落入，需 `retryable`/引擎失败类型佐证 |
| 业务侧优先 | 先 root / 先结果有效性码 | 先结果有效性码 | `RESULT_UNRELATED_OUTPUT` 等明确是「跑完了但结果不合格」，重派无意义 |
| 防抖台账 | 新表/新字段 / `event_skipped.detail` | 后者 | 复用既有审计表，detail 存 epoch 秒，跨 DB 无方言依赖 |
| 恢复主体 | 新实现 / `issue_resume_core` | 后者 | 与 `/resume`、卡片恢复按钮共用置状态+重派+补投语义 |
| 人工提示去重 | 每次评论 / 同失败事件 10 分钟内一次 | 后者 | 避免刷屏，同时窗口后可用新条数刷新可见提示 |

## 实现路径
1. `event_store.latest_failed_event_for_issue`：按 `#n`/`n` 读最近 failed 事件的
   `failure_info` / `failed_node`，老库缺列时返回空（按无法分型处理）。
2. `engine/terminal_failed_recovery.py`：
   - `classify_failed_issue`：结果有效性码/分类 → 业务侧；`root_cause` 平台桶或结构化可重试证据 → 可重试；
     空/其它 → 人工。
   - `recover_failed_issue_from_comment`：同节点 10 分钟防抖、24h 2 次上限 → `issue_resume_core` →
     原 Issue 回帖；超限/业务侧/空证据走人工提示并记 `event_skipped`。
3. `event_pipeline._stage_admit_2` 终态守卫：评论先落待补投台账（沿用 #5304），`failed` 分支再调上述入口；
   `cancelled` 与 bot 路径不动。

## 测试
- `tests/runtime/test_issue_6860_failed_terminal_comment.py`：超时自动恢复、业务侧不重派、空 failure_info、
  cancelled 回归、bot 回归、同节点防抖、24h 上限打标。
- 回归：`tests/runtime/test_issue_6845_resume_comment.py`。