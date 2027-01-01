# Issue #7840 方案设计

## 实现

- 在 `src/domains/runtime/pipeline_status.py` 提供共用纯函数：
  - `parse_issue_view_fields`：解析并校验 `fields` 白名单，非法字段抛出 `IssueViewFieldError`。
  - `project_issue_view`：按 `summary` 预设与 `fields` 选择器投影 events、pipeline segments、`latest_event`、`nodes[].latest_event`，并裁剪 `observability.progress` 长串。
- 三端点通过统一 Query 参数 `summary: bool = False`、`fields: str = ""` 接收；route 层校验失败返回 400 `INVALID_FIELDS`；未启用投影时原样返回对象，保证默认响应不变。
- `summary=true` 投影口径：
  - events：`seq`/`event_type`/`status`/`conclusion`（从结构/文本结论提取并限长脱敏）/`failure_info.error_code`。
  - segments：保留 `seq`/`agent`/`event_type`/`status`/`seq_source`/终态三元组与 `output{conclusion,issue_summary,task_ref,result_ref,failure_info.error_code}`，省略 logs/actions/artifacts/progress 等大字段。
  - `observability.progress` 递归裁剪超长字符串。
- 契约：更新三端点 OpenAPI description 与 Query 参数说明，并再生 `help/api/openapi-baseline.json`、`src/api/frontend/shell/openapi.json`；`help/api/11-issues.md` 补充参数说明。

## 兼容与校验

- `summary=false` 且未传 `fields`：不调用投影，返回原对象。
- 仅传 `fields`：按组投影所选路径；未选中的组保持原样。
- `summary=true` + `fields`：先应用 summary 预设，再按白名单进一步裁剪。