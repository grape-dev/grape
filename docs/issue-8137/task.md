# Task: Issue #8137

## 任务拆解

- [x] 1. `runtime.py`：新增 `_task_skill_metadata` helper（`skill_bound` + `event_type`）。
- [x] 2. `runtime.py`：`list_runtime_tasks` SELECT 追加 `t.event_type`，行组装合并 helper；description 补空值语义。
- [x] 3. `runtime.py`：`list_credential_tasks` 同形改动 + description 同步。
- [x] 4. `runtime_view.py`：视图进程两个 operation 描述同步。
- [x] 5. `tests/runtime/test_issue_8137_task_skill_metadata.py`：三类结构 + 两视图一致性。
- [x] 6. 契约副本重生成：`openapi.json`、`openapi-baseline.json`、`contracts/openapi_baseline.json`（footer 同代）。
- [x] 7. 文档双副本 `help/api/14-runtime.md`、`docs/openapi/14-runtime.md` + 重生成 `help.html`。

## 测试清单

| 用例 | 覆盖 |
|------|------|
| `test_bound_skill_task_reports_skill_and_bound_flag` | 绑定技能任务：`skill` 为真实名、`skill_bound=true`、`event_type` 可核验 |
| `test_skill_less_automation_task_is_distinguishable_from_missing_metadata` | 无技能自动化（`skill_bound=false` + `event_type` 非空）与元数据缺失（`event_type` 为空）可区分 |
| `test_credential_task_view_carries_same_skill_metadata` | 凭据聚合任务视图字段与引擎任务视图一致 |

## 回归范围

- `tests/runtime/test_issue_6698_task_read_visibility.py`（同两端点的可见性与分页契约）
- `tests/kernel/test_help_page_generation.py`（help 产物与 md 源一致）
- `tests/contracts/test_issue_5326_openapi_footer_drift.py`、`tests/api/test_contract_version_guard.py`（契约工件代际）
- `scripts/check-api-docs.py --require-baseline`（docs 面契约门）

## 非本次范围

- 前端任务列表展示、`agent_tasks` 写入侧、派发与技能选择规则、存量数据回填。
