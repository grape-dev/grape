# Issue #7840 — issues detail/pipeline 轻量视图

> Target Branch: weekly-mys | 仓库类型：代码类

## 目标

为 `issues_detail`、`issues_pipeline`、`issues_pipeline_detail` 增加可选 `summary` 与 `fields` 查询参数，降低 33 事件场景下由重复正文与长 progress 导致的响应体量（91KB/50KB），默认行为保持兼容。

## 范围

- In: `src/domains/runtime/routes/issues.py` 三端点参数解析、校验、响应投影与契约描述；`src/domains/runtime/pipeline_status.py` 共用投影纯函数；单测与契约/文档更新。
- Out: 默认响应结构、事件落库内容、前端页面改造。

## 验收标准

- 不传 `summary`/`fields` 时，三端点响应与现有行为一致。
- `summary=true` 时 events 保留 `seq`/`event_type`/`status`/`conclusion`/`failure_info.error_code`，省略 `result` 与 progress 长串；segments 保留摘要与 `task_ref`/`result_ref`，不重复返回正文。
- `fields` 接受逗号分隔的 `events.<field>`/`segments.<field>` 白名单；非法字段返回 400 `INVALID_FIELDS`。
- 33 事件样本摘要模式响应体量显著下降；单测覆盖默认值、摘要、白名单、非法字段，`pytest -q` 全绿。