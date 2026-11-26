# Task Breakdown: Issue #3790

| # | 任务 | 状态 | 验收 |
|---|------|------|------|
| T1 | `engine_select`：`POOL_SOURCE_SCENE_MISSING` 常量 + `get_scene_pool_engine_ids(source_out=)` | DONE | 未登记场景写出 scene_missing，返回语义不变 |
| T2 | `engine_select`：`_alert_scene_missing` 窗口收敛告警 | DONE | 同键窗口内仅 1 行 + suppressed 计数 |
| T3 | `event_pipeline._scene_pool_gate` 回传来源 | DONE | payload["pool_engine_source"] |
| T4 | `event_pipeline` 主派发 / 订阅 / 重派 / 推荐重派显式透传来源 | DONE | 不被推导覆盖 |
| T5 | `_enqueue_pipeline_task` 内层 `enqueue_task` 落 `pool_engine_source` | DONE | agent_tasks 行值正确 |
| T6 | scene_missing 事件 payload 回填 + 失败文案原因码 | DONE | payload 四字段；文案可区分未注册/离线 |
| T7 | `event_store.merge_event_payload` | DONE | 幂等合并、非法 JSON 重建 |
| T8 | `mgmt` 侧 `scene_pool_binding_warning` + `set_repo_scene` 提示 + 模板建仓回执 | DONE | 提示不阻断保存 |
| T9 | 新增测试 `tests/runtime/test_issue_3790_scene_missing_source.py` | DONE | 覆盖上述路径 |
| T10 | 回归：`tests/runtime/test_issue_541_template_scene_id.py` 等 + `make lint` + `scripts/check-arch.py` | DONE | 通过（基线既有失败项除外并记录） |
| T11 | 复审 R1'：A2A direct / remote / None 三分支来源与 payload 闭环 | DONE | `tests/runtime/test_issue_3790_scene_missing_source.py` 34 passed |

## 证据（T11）

- `python3 -m pytest tests/runtime/test_issue_3790_scene_missing_source.py -q` → 34 passed
- 新增用例：`TestA2ANonBroadcastSourcePropagation`（direct/remote/None 三分支 + direct 任务行落来源）
- 关键改动：`a2a_dispatch` 在 `pick_engine` 前单点解析 `_scene_pool_gate` 来源并显式传给
  `_create_direct_task` / `_enqueue_pipeline_task`；`_create_direct_task` 新增
  `pool_engine_source` 形参；`_enqueue_pipeline_task` 新增 `scene_id` 形参用于 payload 回填。