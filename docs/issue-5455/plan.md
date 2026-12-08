# Implementation Plan: Issue #5455

## 方案
- 新增 `src/domains/runtime/scene_name_resolve.py`：单点解析 `(name, source)`。
  - 显式开单人名称优先；
  - 调用 `get_pipeline_config` 取注册表名称，拒绝 `fallback`/`fallback_source`；
  - 缺失返回 `("", "none")`。
- `src/domains/mgmt/pipeline_config.py::_query_scene_by_id` 增加确定性排序
  `ORDER BY updated_at DESC, id DESC`，避免同一 `scene_id` 多记录时名称抖动。
- 读侧接入：
  - 卡片列表 `issues_center._query_tasks`（新增 `scene_name_source`，操作人名从 `issue.carried_context` 批量读取）；
  - 卡片详情 `routes/pipeline._get_issue_pipeline`（新增 `scene_name_source`）；
  - 建单触发响应 `routes/issues` 的场景字段。
- 建单写入：`TaskCreateBody.scene_name` 进入建单链路，存入现有 `issue.carried_context` 的
  `operator_scene_name`（`session_store.set_operator_scene_name`），建单响应返回解析后的
  `scene_name` / `scene_name_source`。
- `get_carried_context` 归一 `#N` / ident 入参，修复流水线详情传入事件 issue_id 时读不到卡片行的问题。

## 风险与缓解
| 风险 | 缓解 |
|------|------|
| 旧卡片依赖 pipelines.json default 显示名称 | 按 Spec 缺失留空 + source=none；新增测试锁定 |
| 新增 SELECT 列影响调用方 | 仅内部 `_query_tasks`，列追加在末尾并按长度兜底 |
| 多记录场景名称抖动 | 注册表查询确定性排序 |

## 测试
`tests/runtime/test_issue_5455_scene_name_backfill.py`：注册表回填、开单人冲突、缺失留空、
fallback 拒绝、卡片列表/详情/建单三入口一致。