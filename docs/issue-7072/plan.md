# Issue #7072 方案设计

## 根因

`_get_issue_title()`（`src/domains/runtime/issues_center.py`）从 events 表取
「最新一条 title 非空事件」的标题——SQL 见 `src/domains/runtime/issues_center_repo.py`
的 `select_latest_event_title`。它只把事件类型名与 `A2A:` 前缀当占位，未按事件类型过滤。
`runtime_blocked` 事件的 title 是失败回执文案，既非类型名也无 `A2A:` 前缀，于是被
当作 Issue 标题返回。调用方（`a2a_dispatch` 建 `a2a_event`、跨流水线交接、派发重派）
拿它当新事件 title，污染扩散。

## 设计

不修某个失败类型，而是把标题来源收敛到「Issue 内容事件」正向白名单：

1. `select_latest_event_title` 增加可选 `event_types` 参数；传入则在 SQL 里追加
   `event_type IN (...)`，不传保持原行为（向后兼容）。
2. `_get_issue_title` 传入 `ALL_ISSUE_EVENTS`（issue_opened/updated/comment/labeled/
   assigned/closed/reopened）。任何运行时/派发事件——无论现有还是未来新增的失败类型——
   都被类型维度整体排除，天然满足「穷尽覆盖」。
3. 保留原有 `issue_opened` payload 兜底与占位过滤；两者都无结果时返回空串，
   调用方走既有固定模板 `A2A: <agent>`，不再回落失败文案。

不改读侧 `resolve_event_title`（#7048）与既有 `source_seq`/`target_agent` 身份契约（#6563）：
前者是历史脏数据的展示兜底，后者已满足结构化字段要求。

## 关键决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 过滤方式 | Issue 内容事件白名单 | 黑名单每遇新失败类型都要补；白名单按构造穷尽 |
| 改动位置 | 标题读取单一出口 `_get_issue_title` | 各派发调用点共用，一处修复全链路生效 |
| 兼容性 | `event_types` 可选、缺省旧行为 | 不破坏其它仓储函数调用方 |
| 无标题时 | 返回空串由调用方模板兜底 | 与既有 `A2A: <agent>` 设计一致 |

## 风险

- 若某仓仅靠非 Issue 内容事件承载标题：由 `issue_opened` payload 兜底覆盖，无回退。
- 仓储函数签名扩展：唯一调用点在 `_get_issue_title`，已同步更新。